# Run the kit on GitHub Actions, from a browser

No Python, no Chrome and no computer to leave running: the kit runs on a GitHub runner, and you start
it and open the results from a browser, on a phone too. Two pieces do it:

- `.github/workflows/scrape.yml` starts the kit's engine on an `ubuntu-latest` runner, runs one
  `scripts/scrape.py` job, encrypts the results and keeps them as a workflow artifact.
- `site/index.html` is a static page (served by GitHub Pages through `.github/workflows/pages.yml`, or
  opened straight from disk) that starts the workflow, lists its runs and decrypts the results in your
  browser.

## Why the results are encrypted

Scraped phones and emails are personal data. Anyone signed in to GitHub can download the artifacts of
a public repository, so the workflow encrypts every result file with a password you keep as a secret,
and **refuses to run in a public repository without one**. In a private repository the password is
optional.

The log and the run summary print counts only, never a scraped name, phone or email.

## Setup, once

1. **Enable Actions on your fork**: open the repository's **Actions** tab and confirm (forks start
   with workflows off).
2. **Add the password**: Settings > Secrets and variables > Actions > New repository secret, name
   `RESULTS_PASSWORD`. Use a long passphrase; you type it on the page to open results.
3. **Optional, proxies**: a secret `SCRAPER_PROXIES` with proxy URLs separated by spaces or new lines
   (`http://user:pass@host:port`). GitHub masks it in the log.
4. **Publish the page**: Settings > Pages > Source: **GitHub Actions**, then run the `pages`
   workflow once (Actions > pages > Run workflow). It is published at
   `https://<you>.github.io/<repo>/` and republished whenever `site/` changes.
5. **Make a token for the page**: a
   [fine-grained personal access token](https://github.com/settings/personal-access-tokens/new) with
   *Only select repositories* set to this repository and one permission, **Actions: Read and write**.
   The page keeps it in the tab (or on the device, if you tick *Remember*) and sends it only to
   `api.github.com`.

## Run a scrape

**From the page**: paste the token, press *Connect*, fill in the search and press *Run on GitHub
Actions*. The run shows up in the *Runs* list, which refreshes itself.

**From GitHub alone**: Actions > scrape > Run workflow, and fill in the same fields. `options` takes
these scrape.py flags only:

`--outreach --mobile-only --has-phone --no-website --has-email --arabic-names --no-email
--no-deep-emails --no-socials --tech --verify-emails --full --whatsapp --no-whatsapp --deep-scan
--min-rating X --min-reviews N --limit N --grid N --reviews N --max-time SECONDS`

Flags that read or write other files (`--exclude`, `--out`, `--keywords-file`) are refused.

## Open the results

On a finished run, press *Open* on the page. If your browser refuses to fetch the artifact directly
(GitHub serves it from a storage host), the run page opens: download the `leads-<run>.zip`
artifact, drop it on the page, and type the password. The page decrypts it in the tab, shows the
first 200 rows, opens the outreach page in a sandbox and offers *Save file* for each file.

Without the page, unzip the artifact and run:

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -md sha256 -in leads.csv.enc -out leads.csv
```

Artifacts are deleted after the days you chose (3 by default).

## Limits

- The runner's IP address is in the US, at a cloud provider. The country field (default `sa`) tells
  Google which country to rank for; the runner's own location still shows. Heavy use (high depth, a
  grid, many runs) can get the runner's IP rate-limited by Google: add proxies.
- A run stops after 120 minutes. A job's own limit is `--max-time` (600 seconds by default).
- Only someone with write access to the repository can start a run, whatever the page's address.
- Every run counts against your Actions minutes (free and unlimited on public repositories on
  standard runners; private repositories have a monthly allowance).
