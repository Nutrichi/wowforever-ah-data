# wowforever-ah-data

The data pipeline behind the iPhone, iPad and Mac app **WoW Forever Auction House**.

About every 15 minutes a GitHub Actions job asks the Blizzard API whether the auction houses of World of Warcraft: Forever
(EU and US, every ruleset, Alliance, Horde and Blackwater) published a new export, and processes the new ones into a
compact price summary per auction house plus price history (hourly for 7 days, daily for 90 days). The results go to
the public CloudKit database of the app: one `House` record per auction house with three files (summary, hourly,
daily) and one `Meta` record.

* `pipeline/run.py`: one run (Python standard library only).
* Rhythm: every run starts the next one about 15 minutes after it started (GitHub's own schedule never fired for this
  repository); the cron stays as a backup, and a run that cannot start the next one opens an issue.
* `pipeline/alerts.py`: price alerts from the app (Alert records in, Hit records out; Apple sends the push). Push texts in six languages, by the `language` of the alert.
* `pipeline/feedback.py`: once an hour, feedback sent from the app becomes an issue in the private app repository.
  The content of a feedback never appears in the logs or in this repository.
* `pipeline/cloudkit.py`: CloudKit Web Services client (server-to-server key, standard library plus `openssl`).
* `pipeline/site_prices.py`: `state/site-prices.json`, the materials of the Taldramir tool on wowforever.be.
* `schema/cloudkit.ckdb`: the CloudKit schema (import it in the CloudKit Console).
* `pipeline/check_api.py`: monthly check that the Forever API still has the shape the pipeline expects.
* `state/state.json`: when Blizzard last published each house.
* `runs/`: a marker per run, the 5 newest are kept.

Credentials are repository secrets and never leave the job. World of Warcraft and Blizzard are trademarks of
Blizzard Entertainment, which does not endorse this project.
