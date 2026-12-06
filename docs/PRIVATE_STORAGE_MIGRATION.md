# Перенос `db-state` в отдельный закрытый репозиторий (`PRIVATE_STORAGE_MIGRATION`)

Документ описывает безопасный перенос состояния бота (`sniper.db` и `settings.json` в Release `db-state`) из публичного репозитория кода `debon25/snipser` в отдельный закрытый (Private) репозиторий GitHub без остановки сбора на долгий срок и без риска потери истории.

> **Важно:** сам код подготовки (`state_store.py check-private-ready`) работает строго в режиме чтения (read-only). Переключение `DB_REPO` и последующая очистка старого публичного релиза выполняются только вручную оператором после прохождения всех проверок ниже.

---

## 1. Архитектура и границы безопасности

1. **Разделение кода и данных:**
   - Публичный репозиторий `debon25/snipser` хранит только исходный код и workflow `.github/workflows/sniper.yml`.
   - Закрытый репозиторий (например, `debon25/snipser-state`, `Visibility: Private`) хранит только неизменяемые проверенные снимки `sniper-state-*.zip`, маркеры готовности `*.ready.json` и маркеры смен `sniper-run-*.start.json` / `*.done.json` в Release с тегом `db-state`.
2. **Защита от утечки через аварийные артефакты GitHub Actions (`sniper.yml`):**
   - На шаге `Restore committed snapshot` команда `python state_store.py restore-release` вызывает `GhRelease.is_private()` и записывает флаг `state_repo_private=true` в `$GITHUB_OUTPUT`. Если GitHub API не вернул булево поле `private`, запуск немедленно останавливается (`StateError`), не считая хранилище публичным по умолчанию.
   - Шаг `Preserve recovery files if release saving failed` (`actions/upload-artifact@v4`) защищён условием:
     ```yaml
     if: always() && steps.restore.outcome == 'success' && steps.save.outcome != 'success' && (github.event.repository.private || steps.restore.outputs.state_repo_private == 'false')
     ```
   - При публичном репозитории кода (`github.event.repository.private == false`) и закрытом хранилище (`state_repo_private == 'true'`) выгрузка `sniper.db` и `settings.json` в публичные артефакты Actions **заблокирована**.
3. **Запрет тихого обнуления:**
   - Ошибка токена (`HTTP 401/403/404`), отсутствие тега `db-state` или сетевой сбой никогда не трактуются как «первый запуск» — смена завершается с ошибкой, не перезаписывая состояние пустой БД.

---

## 2. Создание закрытого репозитория и `DB_REPO_TOKEN` с минимальными правами

1. **Создайте отдельный закрытый репозиторий на GitHub:**
   - Название, например: `debon25/snipser-state`.
   - Видимость: **Private**.
   - Инициализируйте пустым `README.md` (чтобы в репозитории существовала ветка по умолчанию для привязки тега релиза); GitHub Actions в этом репозитории не нужны (можно отключить в `Settings → Actions → General → Disable actions`).
2. **Создайте Release с тегом `db-state` в закрытом репозитории:**
   ```bash
   gh release create db-state \
     --repo debon25/snipser-state \
     --title "Kufar Sniper State" \
     --notes "Immutable verified SQLite snapshots and shift leases"
   ```
3. **Выпустите Fine-grained Personal Access Token (`DB_REPO_TOKEN`):**
   - Перейдите в `GitHub Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token`.
   - **Resource owner:** `debon25`.
   - **Expiration:** например, 90 дней (поставьте напоминание в календарь за 7 дней до истечения для плановой замены секрета).
   - **Repository access:** выберите **Only select repositories** → укажите **только** `debon25/snipser-state` (токен не должен иметь прав записи в `debon25/snipser` или другие репозитории).
   - **Permissions → Repository permissions (строго минимальные):**
     - `Contents`: **Read and write** — необходимо для чтения метаданных репозитория (`is_private()`), списка файлов релиза `db-state`, скачивания и загрузки снимков/маркеров.
     - `Metadata`: **Read-only** (выставляется автоматически).
     - Все остальные разрешения (`Actions`, `Workflows`, `Administration`, `Pull requests` и т.д.): **No access**.

---

## 3. Предпроверка и перенос актуального снимка (до переключения бота)

### Шаг 1. Штатная пауза автоцепочки смен
В публичном репозитории `debon25/snipser` (`Settings → Secrets and variables → Actions → Variables`):
1. Поставьте `SNIPER_CHAIN_ENABLED = false` и `SNIPER_ACTIONS_ENABLED = false`.
2. Если в данный момент идёт смена — дождитесь её штатного завершения (не отменяйте принудительно без необходимости, чтобы шаг `Save immutable snapshot` штатно записал свежий снимок и `*.done.json`).

### Шаг 2. Read-only самопроверка пустого закрытого репозитория (`pre-seed`)
Передайте новый токен через переменную окружения `GH_TOKEN` (в PowerShell: `$env:GH_TOKEN = "<ваш_DB_REPO_TOKEN>"`) и запустите встроенную read-only проверку из корня проекта:

```powershell
python -X utf8 state_store.py check-private-ready `
  --repo debon25/snipser-state `
  --workflow .github/workflows/sniper.yml `
  --stage pre-seed
```

Команда ничего не изменяет и проверяет:
- целевой `--repo` задан в формате `owner/name` и отличается от публичного `debon25/snipser`;
- `is_private()` возвращает `true`;
- тег `db-state` существует и читается текущим токеном;
- нет незавершённых маркеров смен (`*.start.json` без `*.done.json`), число ассетов далеко от лимита 1000;
- в `.github/workflows/sniper.yml` активно условие защиты recovery-артефакта при `state_repo_private == 'true'`.

### Шаг 3. Восстановление последнего снимка, опциональная очистка дублей и загрузка в закрытый репозиторий
1. Восстановите последний подтверждённый снимок из текущего хранилища в отдельную чистую локальную папку `migration_work`:
   ```powershell
   # Чтение из старого репозитория (можно с обычным gh auth)
   python -X utf8 state_store.py restore-release `
     --repo debon25/snipser `
     --db migration_work/sniper.db `
     --settings migration_work/settings.json `
     --baseline migration_work/baseline.db
   ```
2. *(Рекомендуется при переходе на `v4.0.4`)* Выполните локальную обратимую дедупликацию ложных ревизий:
   ```powershell
   python -X utf8 compact_state.py `
     --db migration_work/sniper.db `
     --settings migration_work/settings.json `
     --output migration_work/snapshots `
     --dry-run

   python -X utf8 compact_state.py `
     --db migration_work/sniper.db `
     --settings migration_work/settings.json `
     --output migration_work/snapshots `
     --report migration_work/compaction_report.json
   ```
3. Загрузите проверенный снимок и его маркер `.ready.json` в закрытый репозиторий `debon25/snipser-state`:
   ```powershell
   $env:GH_TOKEN = "<ваш_DB_REPO_TOKEN>"
   python -X utf8 state_store.py save-release `
     --repo debon25/snipser-state `
     --db migration_work/sniper.db `
     --settings migration_work/settings.json `
     --output migration_work/publish_out `
     --baseline migration_work/baseline.db `
     --allow-revision-compaction
   ```

### Шаг 4. Обязательная проверка тестового восстановления ДО переключения (`cutover`)
1. Выполните полную read-only самопроверку со скачиванием и криптографической верификацией архива во временном каталоге:
   ```powershell
   $env:GH_TOKEN = "<ваш_DB_REPO_TOKEN>"
   python -X utf8 state_store.py check-private-ready `
     --repo debon25/snipser-state `
     --workflow .github/workflows/sniper.yml `
     --stage cutover `
     --verify-restore
   ```
   Убедитесь, что в JSON-ответе `"ready": true`, `"is_private": true`, `"committed_snapshots": 1` и заполнен `"verified_restore_counts"`.
2. Выполните контрольное восстановление в отдельную пустую папку `migration_verify` и сверку неизменяемой истории:
   ```powershell
   python -X utf8 state_store.py restore-release `
     --repo debon25/snipser-state `
     --db migration_verify/sniper.db `
     --settings migration_verify/settings.json `
     --baseline migration_verify/baseline.db
   ```
   Сверьте counts в выводе `Restored verified snapshot` с `migration_work/sniper.db`.

---

## 4. Переключение GitHub Actions и контрольные короткие смены

1. В репозитории кода `debon25/snipser` откройте `Settings → Secrets and variables → Actions`:
   - Вкладка **Secrets** → создайте/обновите Repository secret `DB_REPO_TOKEN` со значением выпущенного Fine-grained PAT.
   - Вкладка **Variables** → создайте/обновите переменную `DB_REPO` со значением `debon25/snipser-state`.
   - Поставьте `SNIPER_ACTIONS_ENABLED = true`, оставив `SNIPER_CHAIN_ENABLED = false` на время проверки.
2. Запустите вручную `Actions → Kufar Sniper 4.0 → Run workflow`:
   - `run_minutes`: `5`
   - `continue_chain`: `false`
3. Проверьте результаты первой 5-минутной смены:
   - Шаги `Restore committed snapshot`, `Record that this shift must save...`, `Run one shift...` и `Save immutable snapshot` завершились зелёным.
   - В закрытом `debon25/snipser-state` (`db-state`) появились `sniper-run-<id>.start.json`, новый `sniper-state-*.zip`, `*.ready.json` и `sniper-run-<id>.done.json`.
   - В публичном `debon25/snipser` (`db-state`) новых файлов за эту смену не появилось.
4. Запустите **вторую** 5-минутную смену (`run_minutes = 5`, `continue_chain = false`), чтобы убедиться, что бот успешно восстанавливает уже новый снимок, созданный первой сменой в закрытом репозитории.
5. После двух зелёных коротких смен включите `SNIPER_CHAIN_ENABLED = true` и запустите рабочую смену (`318` минут).

---

## 5. План отката (Rollback)

### Сценарий А: Проблема обнаружена на этапе проверки или первой тестовой смены
Старый публичный Release `db-state` в `debon25/snipser` во время переноса не изменялся и содержит полный проверенный снимок до переключения:
1. В `Variables` поставьте `SNIPER_CHAIN_ENABLED = false` и `SNIPER_ACTIONS_ENABLED = false`.
2. Удалите или очистите переменную `DB_REPO` (тогда выражение `${{ vars.DB_REPO || github.repository }}` в `sniper.yml` вернёт чтение/запись обратно в `debon25/snipser`).
3. Проверьте `python -X utf8 state_store.py restore-release --repo debon25/snipser ...` и включите смены обратно.

### Сценарий Б: Проблема с доступом (`DB_REPO_TOKEN` истёк или отозван) после нескольких дней работы
1. Поставьте `SNIPER_ACTIONS_ENABLED = false` и `SNIPER_CHAIN_ENABLED = false`.
2. Выпустите новый Fine-grained PAT с теми же минимальными правами только на `debon25/snipser-state` и обновите Secret `DB_REPO_TOKEN`.
3. Запустите `python -X utf8 state_store.py check-private-ready --repo debon25/snipser-state --verify-restore`.
   - Если предыдущая смена упала на шаге сохранения и оставила незакрытый `sniper-run-<id>.start.json`, сохраните локальную копию (если запуск шёл на VPS/ПК) или проверьте последний подтверждённый снимок, опубликуйте актуальный архив и закройте смену командой `state_store.py finish-run --repo debon25/snipser-state --run-id <id> --archive <name>.zip`.
4. Включите `SNIPER_ACTIONS_ENABLED = true` и проведите короткую 5-минутную смену перед включением `SNIPER_CHAIN_ENABLED = true`.

---

## 6. Судьба старого публичного `db-state`

Не удаляйте публичный Release `db-state` в `debon25/snipser` сразу после переключения. Убедитесь, что:
1. Закрытое хранилище `debon25/snipser-state` стабильно отработало несколько полных смен без сбоев сохранения/восстановления.
2. Свежий проверенный снимок из закрытого хранилища дополнительно сохранён у вас локально вне GitHub.

Только после этого старые публичные ассеты в `debon25/snipser` можно архивировать локально и удалить вручную по вашему решению, удалив также локальные временные папки `migration_work` и `migration_verify`.
