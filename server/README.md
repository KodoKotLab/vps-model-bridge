# Установка VPS Model Bridge

[← Подключение клиентов](../README.md)

Для сервера нужны Python 3.12 с `venv`, команда `claude` в `PATH` и домен с HTTPS. Установите [Claude Code](https://code.claude.com/docs/en/setup) отдельно под непривилегированным пользователем. Проверьте авторизацию и доступные модели в CLI под тем же пользователем. Используйте подходящий для вашего сценария [способ авторизации](https://code.claude.com/docs/en/legal-and-compliance). Шлюз предназначен для ваших собственных приложений.

## Запуск

Команды выполняются в Bash из корня проекта. Для установки Python-зависимостей достаточно файлов этого репозитория и доступа к индексу пакетов.

```bash
python3.12 -m venv server/.venv
source server/.venv/bin/activate
python -m pip install -r server/requirements.txt
claude --version
python -I -B server/run.py
```

Создайте отдельный длинный случайный ключ шлюза в менеджере паролей. Используйте печатные символы ASCII без пробелов. Введите его в скрытом приглашении. Для службы передайте `CCI_API_KEY` через окружение из хранилища секретов. Если ключа нет и запросить его интерактивно невозможно, запуск остановится.

Скрипт слушает `127.0.0.1:8787` в одном процессе. Для отдельного расположения исполняемого файла задайте `CCI_CLAUDE_BIN` с абсолютным путём к нему. Параметры CLI задаёт сервер. Используйте актуальную сборку с поддержкой [флагов запуска](https://code.claude.com/docs/en/cli-reference). Для проверки интеграции использовалась версия 2.1.358.

### Как обрабатывается запрос

1. Шлюз сверяет ключ доступа и проверяет формат запроса, выбранную модель и историю. Для каждого запроса создаётся закрытая временная папка в `server/.local/`.
2. Отдельный процесс CLI получает историю через стандартный ввод. Текст системных инструкций и схемы клиентских инструментов передаются через временные файлы. Активирован один ход с отключёнными встроенными инструментами, без сохранения сессии CLI.
3. При наличии функций сервер передаёт CLI локальный каталог MCP через стандартные потоки. Этот компонент умеет перечислять функции и отвергает попытки выполнить их на сервере. Клиент получает имя и аргументы, применяет собственные разрешения и возвращает результат в истории следующего запроса.
4. После завершения хода временная папка удаляется. Учёт вызовов Responses API и последний снимок лимитов остаются в памяти одного процесса. После аварийного завершения проверьте остаточные файлы перед повторным запуском.

## HTTPS и маршруты

Замените демонстрационный домен собственным и выберите пример прокси.

- [Caddyfile.multiclient.example](Caddyfile.multiclient.example) открывает все пять маршрутов для Codex Desktop, DSH и OpenCode.
- [Caddyfile.example](Caddyfile.example) открывает первые три маршрута для Codex Desktop.

| Метод | Путь на домене | Внутренний путь | Назначение |
| --- | --- | --- | --- |
| GET | `/api/v1/codex/models` | `/v1/codex/models` | Каталог Codex с уровнями усилия |
| POST | `/api/v1/responses` | `/v1/responses` | Ответ JSON или SSE |
| GET | `/api/v1/usage` | `/v1/usage` | Последний снимок лимитов |
| GET | `/api/v1/models` | `/v1/models` | Список моделей Chat Completions для автоматического обнаружения |
| POST | `/api/v1/chat/completions` | `/v1/chat/completions` | Ответы для DSH и OpenCode |

Caddy [выбирает маршрут](https://caddyserver.com/docs/caddyfile/directives/handle), [убирает префикс](https://caddyserver.com/docs/caddyfile/directives/uri) `/api` и [передаёт запрос шлюзу](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy). Остальные пути дают `404`. Сохраните заголовок `Authorization` и передачу SSE. Порт приложения должен оставаться доступным только локально.

Проверьте синтаксис выбранного файла перед применением. После подключения домена оба запроса без ключа в варианте для трёх клиентов должны вернуть `401`.

```bash
caddy adapt --config server/Caddyfile.multiclient.example --adapter caddyfile
curl -sS -o /dev/null -w '%{http_code}\n' https://gateway.example.invalid/api/v1/codex/models
curl -sS -o /dev/null -w '%{http_code}\n' https://gateway.example.invalid/api/v1/models
```

При переносе действующих клиентов сохраните правила прокси и проверьте модель, потоковый ответ и возврат результата функции на отдельном экземпляре перед переключением трафика. Начните новый чат при смене процесса шлюза. Старые идентификаторы вызовов он не знает.

## Модели и усилие

По умолчанию каталог Codex содержит Sonnet, Opus и Haiku с пятью уровнями. Модель Fable отключена. Скрипт не запрашивает права учётной записи. Оставьте только проверенные для вашей версии CLI модели и уровни.

| Переменная | Область действия | Пример |
| --- | --- | --- |
| `CCI_CODEX_SONNET_EFFORTS` | Sonnet в Codex | `low,medium,high,xhigh,max` |
| `CCI_CODEX_OPUS_EFFORTS` | Opus в Codex | `high,xhigh,max` |
| `CCI_CODEX_HAIKU_EFFORTS` | Haiku в Codex | `low,medium,high` |
| `CCI_CODEX_FABLE_EFFORTS` | Fable в Codex | Пустая строка |
| `CCI_CHAT_MODELS` | Модели в Chat Completions | `sonnet,opus,haiku` |

Для каталога Codex пустая строка скрывает модель. Значение `none` оставляет модель без выбора усилия. Сервер передаёт CLI идентификатор через `--model` и выбранный уровень через `--effort`. При `none` параметр усилия опускается. Для примера с ограниченным набором моделей выполните перед запуском

```bash
export CCI_CODEX_SONNET_EFFORTS=low,medium,high
export CCI_CODEX_OPUS_EFFORTS=high,xhigh
export CCI_CODEX_HAIKU_EFFORTS=''
export CCI_CHAT_MODELS=sonnet,opus
python -I -B server/run.py
```

Если Sonnet или `high` недоступны, после первого запуска на ПК задайте допустимые `model` и `model_reasoning_effort` в `desktop/.local/profile/config.toml`. Для модели без выбора усилия используйте `"none"`.

## Проверка

Запускайте тесты в отдельном окружении без рабочих переменных `CCI_*`. Для тестов не нужны учётная запись, CLI или внешний сервер.

```bash
python -m pip install -r server/requirements-dev.txt
python -m pip check
python -I -B -m pytest -q server/tests
```

Протоколы поддерживают текст и функции, историю передавайте целиком. В Chat Completions доступен один вариант ответа. Параметры генерации вроде `temperature` и `max_tokens` не транслируются в CLI. Размер тела ограничен 16 МиБ, время обработки — 600 секунд. Журнал Responses API хранит до 4096 записей о вызовах функций.

Сразу после запуска `GET /v1/usage` может вернуть `null` для обоих окон. После события CLI ответ содержит `updated_at`, `five_hour` и `seven_day`. В каждом доступном окне есть `used_percentage` и `resets_at`. Время указано в секундах Unix. Периоды зависят от того, какие данные CLI отдаёт для вашего аккаунта.
