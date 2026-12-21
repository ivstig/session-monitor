# Session Monitor

[ТЗ](docs/prd.md) описывает целевой сценарий, пилот и бэклог. [AGENTS.md](AGENTS.md) объединяет правила цикла и разработки. Команды запуска ниже относятся к текущей реализации.

## Компоненты и роли

В документации используй английские названия компонентов и ролей из таблицы. GitHub Apps называй по их именам в GitHub.

| Название | Что делает |
| --- | --- |
| Session Monitor | Локальное приложение показывает сессии Codex и запускает Scheduler. |
| Scheduler | Встроенный компонент Session Monitor запускает Coordinator по расписанию. |
| Coordinator | Ведёт очередь, запускает Developer и Reviewer. Для действий в GitHub использует GitHub App `monitor-coordinator`. |
| Developer | Готовит изменение и выполняет критерии `Done when`. |
| Reviewer | Проверяет PR и публикует решение через GitHub App `monitor-reviewer`. |
| Оператор | Запускает Session Monitor, управляет очередью и решает случаи, требующие участия человека. |

## Шаблоны GitHub

- [Задача для цикла агентов](.github/ISSUE_TEMPLATE/implementation.md) появляется в меню **New issue**. Заполни описание, зависимости и критерии `Done when`.
- [Pull request](.github/pull_request_template.md) автоматически подставляется при открытии PR. Укажи номер Issue, итог изменения и фактические проверки.
- [Типовые сообщения цикла](docs/workflow-message-templates.md) содержат заготовки для решения оператора, ревью и итога пилота.

Локальный дашборд для сессий Codex и задач GitHub. Блок **Needs your input** показывает, где ждут ответа. **GitHub Pipeline** показывает этапы задач на доске.

## Запуск на Windows

Для первого запуска нужны Python 3.11 или новее и PowerShell. Выполни команды установки из папки проекта.

```powershell
python -m venv .venv
./.venv/Scripts/python.exe -m pip install -r requirements-dev.txt
```

Запускай сервер из той же папки.

```powershell
./.venv/Scripts/uvicorn.exe app.main:app --reload --port 8000
```

Открой [Session Monitor](http://127.0.0.1:8000). Приложение читает логи из `%USERPROFILE%\.codex\sessions`. Другой путь можно указать в параметре `CODEX_SESSIONS_DIR`.

## Подключение GitHub

1. Установи GitHub CLI и проверь вход командой `gh auth status`. Для входа используй `gh auth login`.
2. Если в папке проекта ещё нет `.env`, скопируй [.env.example](.env.example) в `.env`.
3. Укажи `GITHUB_REPO=ivstig/session-monitor` или подставь свой `owner/repo`. Перезапусти сервер.
4. В **Issues** открой сохранённое представление **Board** с группировкой по **Status**. В Session Monitor нажми **«Повторить проверку»** и сверь этапы в **GitHub Pipeline**.

Если нужен только мониторинг Codex, оставь `GITHUB_REPO` пустым.

## Запуск Coordinator

Coordinator запускается на том же компьютере, что и Session Monitor. Для него нужны Git, авторизованный GitHub CLI и [Codex CLI](https://learn.chatgpt.com/docs/codex/cli). Команда `codex` должна быть доступна в обычном PowerShell. Если CLI находится в другом каталоге, передай его путь через `--codex`.

Подключи [оба GitHub Apps](#настройка-github-apps) и проверь готовность в том же PowerShell, из которого запускаешь Session Monitor или Coordinator.

```powershell
./.venv/Scripts/python.exe -m app.coordinator --check-readiness
```

Диагностика проверяет Git и доступ к удалённой ветке `main`, создаёт и удаляет временный worktree от `origin/main`, проверяет вход в Codex CLI и GitHub CLI. Она получает токены обеих установок и проверяет чтение нативных статусов от имени `monitor-coordinator`. При сбое команда показывает причину и действие, возвращает код 1 и оставляет очередь без изменений. Coordinator выполняет эту проверку перед обработкой задач.

Для контрольного прогона подготовь отдельную Issue с проверяемым **Done when**. После готовности [изолированного запуска](https://github.com/ivstig/session-monitor/issues/4) поставь Scheduler на паузу, переведи только контрольную Issue в **Todo**, добавь `auto-merge` и передай номер Issue вместо `N`.

```powershell
./.venv/Scripts/python.exe -m app.coordinator --issue N
```

Coordinator переводит задачу в **In progress**, читает актуальное описание, запускает Codex в отдельном worktree, проверяет изменения и открывает PR. Готовый к ревью связанный PR переводит задачу в **In review**. Повторный запуск для этого Issue проверяет CI и запускает Reviewer.

Режим `--watch` опрашивает очередь с интервалом `POLL_INTERVAL_SECONDS`. Остановить его можно через **Ctrl+C**. Для ручного пилота используется один проход с номером Issue.

Состояние временных сбоев хранится в `.venv/coordinator-runs.db`. Целевой порядок остановки и возобновления описан в [FR-03](docs/prd.md#fr-03-восстановление-ci-и-остановки). Проверка переиспользования worktree входит в [#7](https://github.com/ivstig/session-monitor/issues/7). Вопросы о поведении оформляй по [шаблону](docs/workflow-message-templates.md#вопрос-оператору-в-issue).

## Расписание Coordinator

Оператор запускает Session Monitor вручную. Встроенный Scheduler выполняет первый одноразовый проход Coordinator при запуске Session Monitor, затем запускает его с выбранным интервалом. Он вызывает `python -m app.coordinator` без `--watch`.

Запусти Session Monitor из папки проекта в PowerShell командой `./.venv/Scripts/uvicorn.exe app.main:app --reload --port 8000`. Чтобы штатно остановить Session Monitor и его активный проход Coordinator, нажми **Ctrl+C** в этом окне PowerShell.

- При ручном пилоте Scheduler на паузе. Для отдельной проверки расписания после пилота выбери интервал **1 час**. Установленная версия по умолчанию использует 8 часов и поддерживает интервал от 1 до 168 часов.
- В Session Monitor видны время последнего и следующего запуска, результат и причина пропуска.
- Пауза Scheduler запрещает новые запуски Coordinator, но не останавливает мониторинг сессий; уже запущенный проход завершается.
- После закрытия Session Monitor новые проходы не запускаются. После ручного перезапуска Scheduler продолжает с сохранённого состояния без догоняющих повторов.
- Coordinator вызывает GitHub App `monitor-reviewer` через GitHub API.

## Настройка GitHub Apps

1. Переиспользуй App ID `monitor-reviewer` и `monitor-coordinator`, если управляешь обоими приложениями и можешь ограничить их установки репозиторием `ivstig/session-monitor`. Ключ можно заменить с сохранением App ID.
2. В **Permissions & events → Repository permissions** выдай `monitor-reviewer` право **Pull requests → Read and write**. Для `monitor-coordinator` нужны **Issues → Read and write**, **Pull requests → Read and write** и **Contents → Read**. Для squash merge требуется **Contents → Read and write**. Запрос этого права в токене входит в [#9](https://github.com/ivstig/session-monitor/issues/9). При изменении прав подтверди обновление установки, если GitHub об этом попросит.
3. Укажи числовые App ID в `SESSION_MONITOR_REVIEWER_APP_ID` и `SESSION_MONITOR_COORDINATOR_APP_ID` в локальном `.env`. Храни ключи по отдельности вне Git, например в `%LOCALAPPDATA%/SessionMonitor/Secrets` с доступом твоей учётной записи Windows.
4. Загрузи оба ключа в окружение текущего PowerShell. В этом же окне проверь готовность и запускай Session Monitor или Coordinator.

   ```powershell
   $env:SESSION_MONITOR_REVIEWER_PRIVATE_KEY = Get-Content -Raw -LiteralPath "$env:LOCALAPPDATA/SessionMonitor/Secrets/reviewer.private-key.pem"
   $env:SESSION_MONITOR_COORDINATOR_PRIVATE_KEY = Get-Content -Raw -LiteralPath "$env:LOCALAPPDATA/SessionMonitor/Secrets/coordinator.private-key.pem"
   ./.venv/Scripts/python.exe -m app.coordinator --check-readiness
   ```

GitHub CLI личного аккаунта используется для чтения CI, а Git для отправки веток задач. Перед обработкой очереди обязательны два разных App ID и оба приватных ключа. Диагностика подтверждает выдачу токенов с запрошенными правами и чтение. Возможность записи подтверждает пилот: переход Issue, создание PR от `monitor-coordinator` и ревью от `monitor-reviewer`.

Reviewer ждёт успешного `CI / check` и сверяет diff с каждым пунктом **Done when**. Замечания возвращают задачу в ту же ветку и PR. После третьего раунда с замечаниями потребуется решение Оператора.

Если `CI / check` упал, Coordinator передаёт журнал ошибки Developer и оставляет тот же PR. На один PR выделено до трёх попыток, одна на проверенный коммит. Счётчик хранится в `.venv/ci-repairs.db` и сохраняется после перезапуска процесса. Ожидание CI и недоступность GitHub до запуска исправления сохраняют остаток попыток. При исчерпании лимита Issue получает `needs-human` и ссылку на упавшую проверку.

Для сквозного пилота оператор заранее устанавливает `auto-merge` на одну контрольную Issue. Coordinator проверяет актуальный коммит, CI, одобрение Reviewer и разрешение оператора перед merge. Пилот завершается при `Done` и проверенной очистке. GitHub Release в этот прогон не входит.

## Как провести задачу

1. Создай Issue через **Issues → New issue → Задача для цикла агентов**. Опиши проблему, изменение и проверяемые пункты **Done when**. Новая задача получает **Backlog**.
2. Перемести карточку в **Todo**, когда задача готова к разработке. Назначение исполнителя на задачу в **Backlog** также автоматически переводит её в **Todo**. Назначай исполнителя после подготовки критериев. [Автоматические переходы GitHub](https://docs.github.com/en/issues/tracking-your-work-with-issues/learning-about-issues/about-issue-statuses#automatic-status-changes)
3. Coordinator берёт задачу в **In progress**, выполняет локальные проверки и открывает готовый к ревью PR в `main` с `Closes #<N>`. GitHub переводит его Issue в **In review**. При доработке Coordinator возвращает Issue в **In progress** и использует тот же PR.
Перед ревью Coordinator сверяет ветку PR с main. Если ветка отстаёт без конфликта, GitHub App `monitor-coordinator` обновляет ту же ветку; CI и ревью повторяются для нового head. При конфликте Coordinator передаёт Developer список файлов и критерии Issue в worktree существующего PR. Если нужно решение о поведении, Coordinator сохраняет конфликт и останавливается с needs-human.
4. Если появился `needs-human`, проверь причину в Monitor или журнале. На вопрос о поведении ответь в Issue. После решения сними метку. По целевому сценарию Coordinator продолжает с сохранённого этапа в существующей ветке, worktree и PR.
5. После merge в `main` GitHub закрывает Issue по `Closes #<N>` и устанавливает **Done**. Очистка worktree и веток после подтверждённого merge входит в [#9](https://github.com/ivstig/session-monitor/issues/9).

Coordinator выбирает готовые задачи из `Todo` по нативному полю Issue `Priority`: `Urgent`, `High`, `Medium`, `Low`, затем без значения. При одинаковом приоритете первой идёт задача с меньшим номером. Задачи с открытой незавершённой зависимостью `blocked by` пропускаются. Сначала обрабатывается очередь ревью.

### Как оформить PR

Заголовок называет конкретное изменение. Например, «Сохранять фильтры сессий при обновлении». Coordinator использует заголовок актуального Issue.

Поставь `Closes #<N>` в начале описания и заполни три раздела.

- **Зачем** — какую проблему решает PR.
- **Что изменилось** — что теперь работает иначе и где это видно.
- **Проверки** — какие команды или сценарии запустили и какой результат получили.

Для ручных PR заполни [шаблон](.github/pull_request_template.md).

## Переключение на нативные статусы

Перед переключением останови текущий процесс Coordinator и запусти проверку API. Команда выводит доступные нативные статусы и текущий этап каждой открытой задачи вместе со старыми статусными лейблами.

```powershell
./.venv/Scripts/python.exe -m app.coordinator --check-statuses
```

Сверь открытые задачи с доской и выставь этапы вручную, включая старые Issues без статуса. Создай в репозитории лейбл `needs-human` и перенеси на него актуальные ожидания Оператора из старого `status:needs-human`. Coordinator читает только нативные этапы, поэтому старый `status:todo` сам по себе не запускает разработку.

После выкладки проведи отдельный тестовый Issue через **Backlog → Todo → In progress → In review → Done**. Сверь этап на доске и в Pipeline после каждого перехода. Проверь, что старый `status:todo` не запускает разработку из **Backlog**, а повторный опрос не запускает её дважды. Для проверки автоматического merge используй `auto-merge` и подтверждённое ревью.

Для другого репозитория прежний режим доступен при явном `GITHUB_STATUS_MODE=labels`. В этом режиме нужны лейблы `status:todo`, `status:in-progress`, `status:review` и `status:needs-human`. Полный порядок цикла описан в [AGENTS.md](AGENTS.md).
