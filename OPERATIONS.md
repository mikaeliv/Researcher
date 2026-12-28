# Внешняя настройка и запуск

Проект включает PostgreSQL и Redis в Docker Compose. Покупать отдельную БД для начала не требуется. Все пункты ниже выполняются в ваших аккаунтах или на VPS. Не отправляйте токены в чат и не коммитьте их в Git.

## 1. Репозиторий и версии

1. Создайте **приватный** репозиторий GitHub, например `researcher`. Полученный архив распакуйте, затем из корня проекта выполните `git init`, `git add .`, `git commit -m "Initial Researcher MVP"` и добавьте remote своего репозитория. Отправьте основную ветку командой `git push -u origin main` (при необходимости сначала `git branch -M main`).
2. Включите защиту `main`: pull request перед merge и обязательную проверку `CI / test`. Настройте Dependabot или Renovate для обновления зависимостей и Docker-образов.
3. Миграции схемы находятся в `alembic/versions`. При изменении моделей добавляйте новую миграцию через Alembic, коммитьте её вместе с кодом и применяйте перед обновлением контейнеров. Не редактируйте уже применённую миграцию.
4. CI в `.github/workflows/ci.yml` запускается на push и pull request. Для него не нужны продакшен-секреты. Деплой через `.github/workflows/deploy.yml` запускается вручную из GitHub Actions и требует настройки окружения `production`. Добавьте approval rule для окружения, если репозиторий и тариф её поддерживают.

## 2. Ключи внешних платформ

1. Создайте отдельный ключ OpenAI API и установите лимиты расходов в кабинете API. Подписка ChatGPT не предоставляет этому проекту API-бюджет. Запишите `OPENAI_API_KEY` в `.env` только на сервере.
2. Создайте Telegram-бота через BotFather. Создайте **частный канал**, добавьте бота администратором с правом публиковать сообщения. Укажите `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHANNEL_ID` (числовой ID вида `-100...`) и `TELEGRAM_OWNER_ID` в `.env`. ID канала можно узнать через временный служебный запрос Bot API `getUpdates` после публикации сообщения ботом в канале; если webhook или polling уже запущен, остановите его на время проверки.
3. Создайте Reddit API-приложение и получите доступ, разрешённый для вашего сценария. Если доступа нет, оставьте Reddit вне `sources.json`. Не используйте авторизацию личного аккаунта обходными способами.
4. Для YouTube создайте Google Cloud Project, включите YouTube Data API v3, выпустите API-ключ и ограничьте его этим API и IP сервера, если применимо. Укажите `YOUTUBE_API_KEY`.
5. RSS и Stack Exchange начнут работать без пользовательских ключей в пределах доступных квот. Для App Store RSS проверьте доступность ленты выбранного приложения и страны.

## 3. VPS, Docker и БД

1. Арендуйте VPS с Linux и минимум 2 vCPU/4 GB RAM/40 GB SSD. Настройте SSH-ключ, обновления безопасности и firewall. Откройте только SSH; API привязан к `127.0.0.1:8000`, PostgreSQL и Redis наружу не публикуются.
2. Установите Docker Engine и Docker Compose v2. Разверните приватный репозиторий на VPS в отдельной директории.
3. Создайте `.env` из `.env.example`. Замените `POSTGRES_PASSWORD` и тот же пароль в `DATABASE_URL`. Для пароля с `@`, `:`, `/`, `%` используйте URL-кодирование в `DATABASE_URL`. Заполните API и Telegram-ключи, установите `chmod 600 .env`.
4. `docker compose up -d --build`. Контейнер `db` **сам создаст** базу `researcher` и пользователя `researcher` при первом запуске. Контейнер `migrate` применит миграции и создаст таблицы и расширение pgvector. Данные лежат в именованном томе `db_data` и переживают пересборку контейнеров.
5. Проверьте community/category и лимиты в хранящемся в Git `sources.json`, затем выполните seed командой из README. Команда с `--disable-unlisted` обновит источники по имени и выключит старые, не удаляя их и связанные данные.
6. Проверьте `docker compose ps`, `curl http://127.0.0.1:8000/health`, `docker compose logs --tail=100 worker beat bot` и `/status` в личном чате бота. Запустите `/collect`; после появления подходящих кластеров выполните `/publish`.
7. При необходимости внешнего API позже поставьте Caddy как reverse proxy с доменом и TLS; текущий Telegram-бот работает через long polling и не требует домена.
8. Когда ручной запуск проверен, создайте отдельный SSH-ключ для GitHub Actions с доступом только к пользователю деплоя. В secrets окружения `production` добавьте `SSH_PRIVATE_KEY`, `SSH_KNOWN_HOSTS` (отпечаток хоста проверьте отдельно), `SSH_HOST`, `SSH_USER` и `DEPLOY_PATH` (путь к проекту на VPS). Убедитесь, что сервер может делать `git pull` из приватного репозитория. Запускайте workflow `Deploy` вручную только после успешного `CI`.

## 4. Резервное копирование и обновление

1. Запланируйте `scripts/backup.sh` ежедневно через cron. Отправляйте дампы в отдельное хранилище (S3 либо другой сервер), а не храните единственную копию на VPS. Храните секреты и дампы вне Git.
2. Один раз восстановите дамп на отдельной тестовой базе: `pg_restore -U researcher -d researcher_test --clean --if-exists backup.dump`. Для этого сначала создайте `researcher_test`. Зафиксируйте дату и результат проверки.
3. Для обновления используйте ручной workflow `Deploy` либо на сервере `git pull --ff-only origin main` и `docker compose up -d --build`. `migrate` применяет новые миграции перед запуском API и воркера. Перед несовместимой миграцией сделайте дамп и проверьте план отката.
4. Проверяйте ошибки в логах после обновления, квоты источников и счёт API-провайдера. Добавьте внешний мониторинг доступности VPS и отдельное оповещение о падении `worker` и `beat`.

## Восстановление SOCKS-маршрута OpenAI

На Linux VPS панель v2rayA слушает `127.0.0.1:2017`, SOCKS слушает порт `20170`. Контроллер собирается из Researcher и использует уже установленный v2rayA и имеющуюся подписку. Он дважды проверяет кандидата в изолированном ядре, переключает группу `proxy` после завершения текущих запросов Researcher и проверяет рабочий SOCKS. Если проверка после переключения не проходит, контроллер пытается вернуть прежнюю группу. Подписка обновляется после трёх минут отказа с интервалом минимум 30 минут между попытками. Изолированная проверка поддерживает VLESS TCP/REALITY, TCP/TLS, WS/TLS и базовый gRPC/TLS. [API v2rayA 2.5.9](https://github.com/v2rayA/v2rayA/blob/v2.5.9/service/server/router/index.go) · [Официальный образ ядра](https://github.com/v2rayA/v2rayA/pkgs/container/v2raya)

Перед активацией убедитесь, что этим экземпляром v2rayA управляет только один контроллер. Переключение меняет группу `proxy` и может кратковременно прервать соединения других клиентов этого SOCKS-порта. Доступ к API должен соответствовать условиям OpenAI для поддерживаемых регионов. [Регионы OpenAI API](https://developers.openai.com/api/docs/supported-countries)

1. В каталоге `/opt/researcher` должна быть доставлена версия с `src/researcher/proxy_controller.py`. Создайте файл `/opt/researcher-proxy/controller.json` следующими командами. `nano` сохраняет секреты на VPS.

   ```bash
   install -d -m 700 /opt/researcher-proxy
   umask 077
   nano /opt/researcher-proxy/controller.json
   chown 10001:10001 /opt/researcher-proxy/controller.json
   chmod 600 /opt/researcher-proxy/controller.json
   ```

   Формат файла `{"username":"","password":"","subscription":""}`. Укажите логин и пароль локального v2rayA либо используйте поле `token` с токеном панели. При нескольких подписках укажите точное имя нужной подписки. При единственной подписке имя можно опустить. Ключ OpenAI в этот файл не нужен.
2. В `/opt/researcher/.env` задайте указанные ниже значения. `COMPOSE_FILE` нужен и штатному деплою, чтобы он сохранял доступ контроллера к Redis через loopback. При использовании Redis DB, отличной от `0`, задайте `PROXY_CONTROLLER_REDIS_URL=redis://127.0.0.1:16379/<номер>` с тем же номером, который использует worker.

   ```dotenv
   COMPOSE_FILE=compose.yaml:compose.proxy.yaml
   OPENAI_PROXY_URL=socks5://host.docker.internal:20170
   PROXY_CONTROL_ENABLED=false
   ```

3. Запустите контроллер в согласованное окно. Compose добавит Redis порт `127.0.0.1:16379` и может пересоздать его контейнер. Контроллер видит локальную панель через сеть хоста. Команда `--check` запрашивает проверку и при необходимости восстановление маршрута.

   ```bash
   cd /opt/researcher
   docker compose stop -t 90 worker
   docker compose --profile proxy-control up -d --build proxy-controller
   docker compose --profile proxy-control exec -T proxy-controller \
     python -m researcher.proxy_controller --check
   docker compose --profile proxy-control logs --tail 50 proxy-controller
   ```

4. Когда маршрут проверен, задайте `PROXY_CONTROL_ENABLED=true` в `.env` и пересоберите worker. Если ранее был запущен dry-run, дождитесь его завершения или остановите его перед активацией. Затем запросите проверку рабочего маршрута из worker без вызова модели.

   ```bash
   docker compose up -d --build worker
   docker compose exec -T worker python - <<'PY'
   from researcher.config import settings
   from researcher.proxy_control import openai_operation

   if not settings.proxy_control_enabled:
       raise SystemExit("PROXY_CONTROL_ENABLED is off")
   with openai_operation():
       print("OpenAI proxy ready")
   PY
   ```

   Проверяйте готовность из контроллера командой `docker compose --profile proxy-control exec -T proxy-controller python -m researcher.proxy_controller --status`. Если допуск ещё закрыт, посмотрите `docker compose --profile proxy-control logs --tail 80 proxy-controller`. Контроллер продолжит поиск маршрута после истечения ожидания клиента. Повторите проверку после `proxy_switched` или после восстановления текущего узла. `OpenAI proxy ready` подтверждает сетевой маршрут. Для проверки API-аккаунта и модели нужен отдельный вызов с ними.

При недоступности прокси новые публикации ждут следующего штатного цикла обработки. Dry-run останавливается с явной ошибкой доступности, чтобы частичный результат не выглядел завершённым. Повтор HTTP-запроса внутри клиента допускается один раз после ошибки установления соединения и после нового допуска контроллера. При HTTP 403 или ошибке чтения ответа клиент сразу возвращает исходную ошибку.

Для отката задайте `PROXY_CONTROL_ENABLED=false`, пересоздайте worker и остановите `proxy-controller`. Контроллер не восстанавливает автоматически узел, который был выбран до его запуска.

## Ожидаемые затраты

- VPS: приблизительно $12–25/мес., зависит от провайдера и региона.
- Отдельная копия БД: примерно $3–10/мес. при небольшом объёме.
- AI API: задайте стартовый лимит $20/мес.; реальная сумма зависит от числа обработанных текстов и модели.
- Telegram, PostgreSQL, Redis, Docker, GitHub CI в пределах бесплатных квот не требуют отдельного платежа.
- Reddit или платные поставщики отзывов могут иметь собственные условия и тарифы; в расчёт минимального MVP не включены.
