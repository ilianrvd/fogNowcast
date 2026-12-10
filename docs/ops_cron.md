# Планирано пускане през cron-job.org

GitHub Actions не пуска редовно собствения си `schedule` (изпълненията се бавят и се пропускат), затова workflow-ите се задействат от [cron-job.org](https://cron-job.org) през `workflow_dispatch`.

## `ingest-ntu-live` (на 15 мин)

Правило на НТУ: най-много една заявка към `/mto/data` на 15 мин. Всяко изпълнение прави точно една заявка към `/mto/data` (и една към `/temperaturefallback`, който се обновява също на 15 мин).

**Токен.** GitHub → Settings → Developer settings → Fine-grained personal access tokens. Собственик: `ilianrvd`. Достъп само до repo `fogNowcast`. Права: **Actions: Read and write**, друго нищо.

**Задача в cron-job.org.**

| Поле | Стойност |
|---|---|
| URL | `https://api.github.com/repos/ilianrvd/fogNowcast/actions/workflows/ingest-ntu-live.yml/dispatches` |
| Метод | `POST` |
| Тяло | `{"ref":"main"}` |
| Заглавия | `Authorization: Bearer <токен>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`, `User-Agent: cron-job.org` |
| Разписание | на 15 мин, със отместване 5 мин: минути 5, 20, 35, 50 |
| Успешен отговор | HTTP 204 |

Отместването е, защото НТУ публикува на :00, :15, :30, :45 и записът се появява след няколко минути.

**Pages.** Settings → Pages → Source: *Deploy from a branch*, клон `gh-pages`, папка `/ (root)`. След първото изпълнение файловете са на `https://ilianrvd.github.io/fogNowcast/obs/ntu_latest.json`. Pages връща `Cache-Control: max-age=600`, така че клиентът може да види до 10 мин по-стари данни.

Токенът не се записва в repo-то. Ако изтече, задачата в cron-job.org връща 401.

## `archive-metar` и `archive-openmeteo` (веднъж на ден)

От 2026-12-01. Вграденият `schedule` на GitHub пусна `archive-metar` (04:07 UTC) с 9 ч закъснение на 29.11 и с 11 ч на 30.11, а `archive-openmeteo` (04:37 UTC) на 30.11 с 11 ч закъснение и на 1.12 изобщо не го пусна. Затова и двата работни процеса се пускат от cron-job.org, а `schedule` е махнат (иначе закъснялото пускане идва втори път в същия ден).

Двете задачи са копие на `ingest-ntu-live`, със същия токен и заглавия и тяло `{"ref":"main"}`:

| Задача | URL | Разписание |
|---|---|---|
| `archive-metar` | `https://api.github.com/repos/ilianrvd/fogNowcast/actions/workflows/archive-metar.yml/dispatches` | всеки ден 04:07 UTC |
| `archive-openmeteo` | `https://api.github.com/repos/ilianrvd/fogNowcast/actions/workflows/archive-openmeteo.yml/dispatches` | всеки ден 04:37 UTC |

`archive-openmeteo` без входове взима `budget` = 7 500 повиквания (виж [openmeteo_archive.md](openmeteo_archive.md)). Две пускания в един ден не развалят нищо, само изразходват още 7 500 от 10 000-те безплатни повиквания на Open-Meteo за деня.

## Наблюдение: да разберем, ако данните спрат

Две независими нива (от одита на етап 1, 2026-11-25).

**1. Известие в cron-job.org.** В задачата `ingest-ntu-live` (раздел *Notifications*) се включва известие при неуспешно изпълнение и при спиране на задачата заради много неуспехи. Това хваща изтекъл токен (HTTP 401), срив на GitHub API и спряна задача. Не хваща изпълнение, което GitHub е приел (204), но което после пада.

**2. Общата проверка на час в портала.** От 2026-12-10 (решение на Илиан за общ контрол) тук няма собствена `health.yml`. Проверява порталът: `.github/workflows/health.yml` в [ilianrvd.github.io](https://github.com/ilianrvd/ilianrvd.github.io), на всеки час в :40 от cron-job.org (задачата, която преди викаше `health.yml` тук). Праговете за fogNowcast са в `health/checks.json` там, описани в `docs/health.md` там:

- `ntu_latest.json` или последната заявка към НТУ (`ntu_fetch_state.json` `last_request_at`) са по-стари от 45 мин (15 мин цикъл + 10 мин кеш на Pages + едно пропуснато изпълнение);
- клон `archive-live` или `archive-fallback` не е обновяван от 60 мин;
- под 50 станции (нормално ~95);
- над 50 % от станциите с `late` или `fallback_unknown`, над 20 % с `t_frozen`;
- `fog/fog_points.json` е по-стар от 45 мин, клон `archive-metar` от 30 ч;
- някой от файловете не може да се прочете.

При проблем порталът отваря едно общо issue „health: проблеми с данните“ в ilianrvd.github.io, назначено на Илиан, и само обновява текста му, докато проблемът трае. Затваря се, когато всичко е наред. Резултатът е и в клон `health` там (`health.json`).

**Какво не се хваща:** ако спре самият cron-job.org, не тръгва нито ingest, нито проверката на портала. Това се вижда само по известията на cron-job.org (ниво 1) и по възрастта на данните при потребителите.
