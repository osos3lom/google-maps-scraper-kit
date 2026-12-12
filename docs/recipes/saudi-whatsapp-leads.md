# Saudi business leads for WhatsApp and Instagram outreach: a recipe

In Saudi Arabia most businesses answer WhatsApp and Instagram, and few read email. This recipe
turns a Google Maps search in a Saudi city into a list you can work one chat at a time: each
business's mobile number as a WhatsApp link, its Instagram and Snapchat, and its Arabic name.

## Step 1: Run one search

Start the engine, then search one trade in one city with `--country sa`:

```bash
python3 scripts/engine.py start
python3 scripts/scrape.py "real estate agencies in Jeddah" --city "Jeddah, Saudi Arabia" --depth 5 --country sa
```

`--country sa` turns on the Saudi phone columns:

- `phone_e164`: the number in international form, `+9665…` or `+9661…`.
- `phone_type`: `mobile` (05X), `landline` (01X), `unified` (9200…), `tollfree` (800…) or `other`.
- `whatsapp_link`: a `https://wa.me/9665…` click-to-chat link, for mobiles only. WhatsApp runs on
  mobile numbers, so landlines, unified and toll-free numbers get none.

The social columns add `snapchat` and `whatsapp` (a chat link the business publishes on its own
website) to Instagram, Facebook, LinkedIn, TikTok, YouTube and X.

## Step 2: Search in Arabic too

Many Saudi listings are indexed under their Arabic name. The kit ships a batch file with Arabic and
English terms for one trade; copy it and change the trade and city:

```bash
python3 scripts/scrape.py --keywords-file examples/queries.saudi.txt --city "Jeddah, Saudi Arabia" --country sa
```

`--arabic-names` adds `title_ar`, each business's name as Google shows it in Arabic, next to `title`.
It runs the same search once more with Google in Arabic, so it doubles the run's time and its
traffic to Google:

```bash
python3 scripts/scrape.py "real estate agencies in Jeddah" --city "Jeddah, Saudi Arabia" --country sa --arabic-names
```

## Step 3: Cover a whole city

One search stops at about 120 listings, and Riyadh and Jeddah have far more. Split the city into a
3 x 3 grid of map tiles:

```bash
python3 scripts/scrape.py "real estate agencies in Riyadh" --city "Riyadh, Saudi Arabia" --country sa --grid 3
```

That is 9 jobs, run one at a time, deduped on `place_id`. A grid is more likely to trip Google's rate
limits: add proxies (`--proxy`) for large or repeated runs.

## Step 4: Build the outreach page

`--mobile-only` keeps the businesses with a mobile number. `--whatsapp-text` pre-fills a first
message in each WhatsApp link, with `{name}` replaced by the business's name (its Arabic name with
`--arabic-names`). `--outreach` writes a page next to the CSV with one card per business and its
WhatsApp, Instagram, Snapchat, call and map buttons, WhatsApp chats first:

```bash
python3 scripts/scrape.py "real estate agencies in Jeddah" --city "Jeddah, Saudi Arabia" --country sa \
  --arabic-names --mobile-only --outreach \
  --whatsapp-text "السلام عليكم {name}، ..."
```

Open `results-<id>-outreach.html` on your phone or desktop and work down the list: each button opens
one chat, and you read and send each message yourself. The page sends nothing and runs no script.

`scripts/leads.py` rebuilds the page from a saved file, after a filter if you like:

```bash
python3 scripts/leads.py results-abc12345.csv --min-rating 4.5 --outreach
```

## Step 5: Find who already advertises

`--tech` reads each website for ad pixels, now including the Snapchat pixel, which Saudi advertisers
use heavily. It sorts by `intent_score`, which also counts a WhatsApp chat as a way to reach the
business, not only an email:

```bash
python3 scripts/scrape.py "dental clinics in Riyadh" --city "Riyadh, Saudi Arabia" --country sa --tech
```

## What to expect

In a test run of real estate agencies in Jeddah, 44 of 80 businesses had a mobile number and so a
WhatsApp link, 15 published a WhatsApp chat link on their own website, and 21 had an email. Your
numbers will differ by trade and city.

- About half of Saudi listings have no website, so their Instagram, Snapchat and WhatsApp links can
  only come from the phone number on Google Maps.
- A mobile number may still not be on WhatsApp. The link opens a chat if it is. The kit never checks
  who is registered: that breaks WhatsApp's terms and gets numbers banned.
- Arabic websites are recognised as the business's own: the check reads Arabic-Indic digits and
  common trade words in Arabic.

## Responsible outreach

- Write to each business yourself, one chat at a time. Do not send bulk or automated messages: WhatsApp
  bans numbers that do, and its Business Policy requires opt-in before a business starts a chat
  through its API.
- Saudi Arabia's Personal Data Protection Law applies to the numbers you keep, and the Communications,
  Space and Technology Commission regulates unsolicited messages. Keep only what you need, say who you
  are, and stop when someone asks you to.
- The Saudi working week is Sunday to Thursday. Avoid prayer times, and expect business hours to shift
  in Ramadan.
- Read [Responsible use](../../README.md#responsible-use) in the kit README.

## Related

- [Restaurant leads recipe](restaurant-leads.md)
- [Google Maps scraper in Python](../google-maps-scraper-python.md): every flag in one table
- [Kit README](../../README.md)
