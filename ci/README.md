# Full-stack integration gate

## Release candidate

`release-e2e.yml` accepts a manual release run from private `overmindv/docs` on `main`.
Pass the contents of the published `release.json` from infra and the full
`tests_ref` SHA used in the reusable workflow reference. The caller needs
`contents: read`, `packages: read` and access to the candidate GHCR packages.
Do not grant candidate package access to public Infra or Tests workflows.
No cross-repository source token is needed for Feed or Sandbox.

The job checks out only tests and the infra SHA from the manifest. The infra
SHA must be in the history of `main`. The job creates
a new Compose project with credentials from `prepare-env.sh`; a failure does
not fall back to a shared account. It removes build contexts, disables Kafka
UI and publishes frontend and gateway on loopback only. The hosted runner
starts the real go-judge profile. This is a disposable test stack, not a
production isolation check.

`observed-release.json` records the manifest checksum, tests and infra SHAs,
the source SHAs checked against image labels, and the image ID and state of
each container. Compose cannot rebuild any image or pull a tag during startup.
API/browser results and failure diagnostics are published only after the
credential scan, separately from the observed stack. The job never uploads
the generated env file. A stack receipt alone does not mean the journeys passed.

For a local config check with Docker Compose 2.24.4 or newer, use a checkout
of the infra SHA from the manifest and a new run directory:

```sh
python3 scripts/release_stack.py render --manifest /path/to/release.json \
  --infra /path/to/infra --run-dir /tmp/release-ci-0123456789ab
```

This does not pull images or start containers. Do not use a shared Docker host
for the full release job.

## Source-based integration

`.github/workflows/e2e.yml` runs harness/privacy checks on tests pull requests.
The full reusable gate is invoked by the private recommendations repository. It
loads dependencies at the full commits in `source-refs.json`, starts a fresh
Compose project with `sandbox` and `gojudge`, and executes all six API scenarios
plus the real student/author browser journey on laptop and phone viewports.
Other per-service e2e callers are not enabled by this change.

Update the manifest when a coordinated service change must be verified. A caller
of the reusable workflow may explicitly override its own service with the caller
SHA; recommendations uses its caller SHA before private-source extraction. All
other checkouts stay pinned. `observed-source-refs.json` in the evidence artifact
records the actual Git HEADs, including tests/caller and the archive checksum. The refs are an input snapshot, not a claim
that every run passed. The Actions result is the evidence for that exact snapshot.

The caller uses its own `GITHUB_TOKEN` for private recommendations; private sandbox
source is verified from its committed snapshot as described below. No personal
access token is installed. The generated infra `.env` supplies bootstrap credentials directly
to the Python runner; passwords are never CLI arguments. Only evidence that passes
the credential/JWT scan is uploaded. Playwright trace, HAR, video, and session
storage remain disabled. Do not upload `.env` or local fixture files.

Local equivalent (after starting a dedicated stack with real gojudge):

```sh
.venv/bin/python scripts/run_e2e.py --infra-env ../infra/.env
# Optional: retain synthetic accounts for local browser review (file mode 600).
.venv/bin/python scripts/run_e2e.py --infra-env /path/to/dedicated/.env \
  --browser-env /path/outside/repo/live-fixtures.env
```

For direct pytest runs, provide `BOOTSTRAP_SUPERUSER_EMAIL` and
`BOOTSTRAP_SUPERUSER_PASSWORD` from that dedicated stack; there are no defaults.

The deterministic programming scenario creates its own task, verifies three public
examples with correct Python DP, and rejects incorrect code. It replaces a test
that assumed a pre-approved external task already existed and accepted either
verdict. Collection coverage remains the request/queued-job contract; external
website parsing, candidate review, and hidden judge cases are not claimed here.

Reporting regression checks: `python -m pytest unit_tests`. The API selector is
`python -m pytest -m 'e2e and not skip_ci'`. Browser scenarios still run if an API
scenario fails, so both student and author evidence is available for diagnosis.

## Проверка публикации материалов

Сценарий `tests/test_material_review.py` использует одноразовый стенд с Users,
Entities, Content и Gateway. Для темы тест создаёт двух рецензентов через
`REVIEW_FIXTURE_USERS_URL`. Они одобряют публикацию и последующие версии правки.

В Users настройте `USERS_ENTITIES_URL` и `USERS_REVIEW_GRANTS_TOKEN`.
Content читает право рецензирования через `CONTENT_REVIEW_USERS_URL` и
`CONTENT_REVIEW_USERS_TOKEN`, баллы через `CONTENT_REVIEW_RATINGS_URL` и
`CONTENT_REVIEW_RATINGS_TOKEN`. Для баллов можно использовать собственный endpoint
Content с `CONTENT_EDITORIAL_SCORES_MODE=enabled` и
`CONTENT_EDITORIAL_SCORES_TOKEN`. Для обоих источников нужны отдельные токены.
Content допускает HTTP к источникам на loopback и требует HTTPS вне loopback.

Перед запуском задайте `BASE_URL`, `REVIEW_FIXTURE_USERS_URL` и реквизиты
bootstrap-администратора проверяемого стенда. Запустите команду из каталога Tests.

```sh
OVM_E2E_ISOLATED_STACK=1 OVM_MATERIAL_REVIEW_E2E=1 .venv/bin/python -m pytest -q tests/test_material_review.py
```

Сценарий проверяет скрытый черновик, новую версию с устаревшим одобрением,
конфликт публикаций, перенос правки и возврат старого текста новой версией.
Созданные материалы остаются в одноразовой базе до завершения прогона.

## Проверка учебного плана

Используйте одноразовый стенд для проверки публикации материалов, дополнив его
Tasks, Recommendations и Kafka. Нужен Gateway с полем `ITTaskInput.estimatedMinutes`.
В Tasks включите публикацию оценок (`TASKS_LEARNING_OUTCOMES_ENABLED=true`), в
Content включите события материалов (`CONTENT_ACTIVITY_ENABLED=true`). В
Recommendations подключите снимки каталога Entities, задач и материалов, включите
учебные события, оценку знаний и адаптивные планы с фиксированными политиками.
Параметры политик описаны в конфигурации Recommendations. Для локального
пересчёта достаточно окна `RECOMMENDATIONS_STUDY_ADAPTATION_WINDOW=2s`.

```sh
OVM_E2E_ISOLATED_STACK=1 OVM_ADAPTIVE_PLAN_E2E=1 .venv/bin/python -m pytest -q tests/test_learning_plan.py
```

Сценарий проверяет порядок тем, неопределённость диагностики и недельный бюджет.
Студент читает опубликованный материал, отправляет решение на оценку и меняет
бюджет. В пересчитанном плане должна сохраниться та же подтверждённая оценка.
Повтор доставки одного события дополнительно проверяют компонентные тесты
Recommendations `TestKafkaEvidenceCommit` и
`TestPostgresGoalCompletionRollsBackAndReopensOnCorrection`.

## Проверка рейтинга

На изолированном стенде учебного плана включите события вклада Content
(`CONTENT_CONTRIBUTION_ENABLED=true`) и выполнения целей Recommendations
(`RECOMMENDATIONS_GOAL_COMPLETION_ENABLED=true`). Поднимите Rating с обработкой
учебных и редакторских событий и подключите его к Users и Gateway.

```bash
OVM_E2E_ISOLATED_STACK=1 OVM_RATING_E2E=1 .venv/bin/python -m pytest -q tests/test_rating.py
```

Сценарий проверяет начисления за решение, цель и публикацию, отмену баллов после
скрытия материала и выход из публичной таблицы. Дневной лимит и дедупликацию
целей проверяют компонентные тесты Rating.

## Проверка восстановления доставки оценок

Используйте чистый одноразовый стенд с Kafka, Tasks, Recommendations и Rating.
Включите отправку и приём учебных оценок, а также учебные начисления Rating.
Топик `learning.outcome.v1` должен иметь одну партицию и начинаться с нулевого
смещения. Проект Docker должен иметь уникальное имя вида
`ovm-graded-<16 шестнадцатеричных цифр>` и сервисы `kafka`, `recommendations-db` и `api-gateway`. Опубликуйте
порт Gateway 8081 только на loopback (127.0.0.1).
Контроллер ожидает рабочую проверку здоровья Kafka, порт 9092 внутри контейнера
и стандартные переменные PostgreSQL в контейнере `recommendations-db`.

Задайте локальный `BASE_URL` и реквизиты bootstrap-администратора стенда.
Из каталога Tests запустите:

```sh
OVM_E2E_ISOLATED_STACK=1 .venv/bin/python scripts/restart_recovery.py --project "$PROJECT"
```

Контроллер останавливает Kafka, студент получает два результата и повторяет
запрос на оценку. После запуска брокера контроллер отправляет те же записи в
обратном порядке и ждёт подтверждения от Recommendations и Rating.
В отчёт попадают только количество оценок и число начислений.

## Расположение полного gate

Recommendations — закрытый репозиторий, deploy keys запрещены организацией. Поэтому
полный reusable e2e вызывается из его workflow с собственным GITHUB_TOKEN. В tests PR
выполняются проверки harness/privacy/выбора тестов; полноценный результат ищется в
recommendations Actions. Caller фиксирует tests_ref и workflow SHA; личные PAT в
CI не добавляются.


## Private sandbox source

The recommendations caller owns an immutable `ci/vendor/sandbox.tar.gz` snapshot
and `sandbox-source.json` manifest in its **private** repository. The archive is
created with `git archive` from the committed sandbox ref; untracked or working
changes are not included. Its manifest records `repository`, full `commit`, and
SHA-256 of the archive bytes. This avoids persisting a broad cross-repository token
or changing sandbox visibility. Never copy this archive into the public tests repo
or upload it as test evidence.

Before building, the tests workflow verifies the repository, requires the manifest
commit to equal `ci/source-refs.json`'s sandbox pin, verifies SHA-256, and extracts
with Python tarfile's `data` safety filter. A missing/mismatched snapshot fails the
build. When sandbox changes, regenerate the archive+manifest in recommendations
and update the pin together. This temporary duplication can be removed when a
scoped cross-repository CI credential is available.


The recommendation API scenario creates an active topic and two linked tasks via
admin GraphQL, then checks the real `practicePlan` through the gateway. It asserts
START_TOPIC initially, PRACTICE_GAP after a stored wrong answer, and exclusion of
the solved task with NEXT_CHALLENGE after acceptance. An unavailable recommendation
service cannot pass this scenario. This is API coverage; the browser journey still
covers author publication and student answers/history, not the `/practice` page.

## Именные Kafka-клиенты

Для отдельной транспортной проверки нужны соседние checkout закрепленных
коммитов сервисов, Docker Compose и OpenSSL:

```sh
python3 scripts/run_graded_e2e.py --workspace /path/to/overmindv --kafka-tls
```

Если сети Docker пересекаются с выбранными подсетями, передайте две свободные
сети через `--subnets`. Общий брокер и рабочие БД этот запуск не использует.

TLS-режим запускает Entities, Tasks, Recommendations, Sandbox, Content и Feed.
Проверяются Python/Go, события каталога и задач в Feed, а также реальные события
черновика и ревизии Content в Kafka. Проверка черновика не заменяет приемку
ревью и публикации материала. Затем все шесть клиентов перезапускаются,
сценарии повторяются, сравниваются offsets и ID старой карточки Feed.
Перед записью Content проверяется чтение каталога через gRPC Gateway с таймаутом
30 секунд. Повторяется только ответ `SERVICE_UNAVAILABLE`, мутации не повторяются.

Каждая учетка должна получить `TopicAuthorizationException` при записи в чужой
топик. В этой CLI-пробе отключена идемпотентность producer, чтобы проверка `Write`
не требовала кластерных прав `InitProducerId` у read-only клиента Feed. Настройки
самих сервисов не меняются. Listener 9092 и ACL `ANONYMOUS` должны отсутствовать.

Успешный запуск сохраняет `kafka-services.json` с позициями групп, счетчиками
и ID сценариев. Квитанции и Allure проходят проверку секретов; сырые Kafka-сообщения
в отчет не входят. Содержимое временного каталога целиком публиковать нельзя:
там остаются локальные ключи и пароли стенда. В конце контейнеры останавливаются,
данные и сети не удаляются.

Этот прогон не подтверждает переключение рабочего брокера. Для него отдельно
выбираются окружение и окно перезапуска с сохранением данных и offsets.
