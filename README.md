# thinkbroadband BQM

The Python collector archives Broadband Quality Monitor CSVs in S3 and imports them into MySQL. The [PHP dashboard](#dashboard) charts latency and packet loss.

## Collector setup

Use Python 3.9+ on Unix. Keep the collector, credentials and spool outside the document root. From the repository root, create a virtual environment and a private copy of [collector-example.env](collector-example.env).

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
test -e collector.env || install -m 600 collector-example.env collector.env
```

See [shared hosting](#shared-hosting) if Python or pip is unavailable.

### MySQL

Create a database, run [schema.sql](schema.sql) and grant the collector SELECT, INSERT and UPDATE on the three tables.

For each **Share CSV for Yesterday** URL, run `.venv/bin/python bqm_collect.py new-id` and substitute the generated ID and monitor details below.

```sql
INSERT INTO bqms (id, name, csv_url, source_timezone, collect_from)
VALUES ('01ARZ3NDEKTSV4RRFFQ69G5FAV', 'Home', 'PASTE_SHARE_CSV_URL',
        'Europe/London', '2026-12-15');
```

- `collect_from` starts coverage. Use yesterday to start without a backfill.
- `source_timezone` defines day boundaries and applies to timestamps without offsets. Check a summer export to distinguish UK local time from UTC.
- Keep IDs stable and back up `bqms`. Edit `name` to rename a monitor or set `enabled = FALSE` to pause scheduled collection.

### Storage and credentials

Edit `collector.env` with MySQL settings, a private S3 bucket, signing region and an absolute spool path shared by all runs. Single-quote shell metacharacters. Configure [AWS credentials](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html) for the cron account.

Grant `s3:ListBucket` on the bucket and `s3:GetObject` and `s3:PutObject` on its objects, plus any required KMS permissions. For path-style storage, uncomment the endpoint and addressing style in the example. Omit the bucket from the endpoint. The provider must support ListObjectsV2, SHA-256 checksums and [conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html) with `If-None-Match: *`.

## Schedule and run

Adjust the path, test manually, then add this command to DirectAdmin Cron.

```sh
cd /home/account/bqm && set -a && . ./collector.env && set +a && .venv/bin/python bqm_collect.py collect
```

Yesterday’s download window runs from 00:30 to midnight in `Europe/London`. Schedule retries, for example at 03:00, 09:00, 15:00 and 21:00 UK time. Capture cron output. Exit status 1 means failure or incomplete coverage. For diagnostics, use `--verbose collect`.

## Recovery and backfill

The next run retries failed uploads from the spool and failed daily imports from S3. It logs missing dates. For partial days, check `bqm_import_days` for `sample_count < expected_count`.

Download a CSV from **Details & History**. In the collector directory, use the monitor’s ID and your file path.

```sh
set -a && . ./collector.env && set +a &&
.venv/bin/python bqm_collect.py backfill 01ARZ3NDEKTSV4RRFFQ69G5FAV /path/to/history.csv
```

Each day commits separately. Rerun to resume. S3 retains the original CSVs, including `Score`, under `<id>/daily/YYYY-MM-DD.csv` (2 MiB limit) or `<id>/backfill/<sha256>.csv` (64 MiB limit).

Daily and history files can fill each other’s gaps. Overlaps must agree, except that missing rejected-poll counts can be supplied later. Readings must follow the same 100-second cadence. UK days expect 864 readings, 828 in spring and 900 in autumn on clock-change days. Repeated times need explicit offsets or a unique UTC sequence in file order.

## Dashboard

1. Enable PHP 8.1+ and PDO MySQL. Upload the contents of [public_html/](public_html/) to the document root.
2. Copy [bqm-dashboard-config-example.php](bqm-dashboard-config-example.php) to `bqm-dashboard-config.php` one directory above the document root, or set `BQM_DASHBOARD_CONFIG` to its absolute path. Give PHP read access and use a database user with SELECT on `bqms` and `bqm_readings`.
3. Restrict site access if the graphs are private. Open the domain to view or print the charts on A4 landscape.

The display timezone defaults to `Europe/London`. Daily charts show individual readings, Monday–Sunday weeks use 15-minute intervals and months use hourly intervals. Gaps indicate missing data.

- Latency shows the mean of interval averages and the min–max range. Intervals without replies contribute no latency.
- Packet loss divides total lost polls by total sent. Dots mark worse individual intervals on weekly and monthly charts.

## Offline tests

```sh
python3 -m unittest discover -s tests
php tests/dashboard.php
```

## Shared hosting

If Python 3.9 lacks `ensurepip`, bootstrap pip in the virtual environment.

```sh
python3 -m venv --without-pip .venv &&
curl -fsSL https://bootstrap.pypa.io/pip/3.9/get-pip.py -o .venv/get-pip.py &&
.venv/bin/python .venv/get-pip.py &&
.venv/bin/python -m pip install -r requirements.txt
```

For older hosts, install [uv](https://docs.astral.sh/uv/guides/install-python/) and Python 3.12 locally with limited concurrency. Substitute `.venv312` for `.venv` in the commands above.

```sh
mkdir -p .bqm-tools &&
curl -fsSL https://astral.sh/uv/install.sh -o .bqm-tools/uv-install.sh &&
UV_UNMANAGED_INSTALL="$PWD/.bqm-tools" sh .bqm-tools/uv-install.sh &&
export UV_CONCURRENT_INSTALLS=1 UV_CONCURRENT_CACHE_READS=1 \
       UV_CACHE_DIR="$PWD/.bqm-tools/cache" UV_PYTHON_INSTALL_DIR="$PWD/.bqm-tools/python" &&
.bqm-tools/uv venv --managed-python --python 3.12 .venv312 &&
.bqm-tools/uv pip install --python .venv312/bin/python -r requirements.txt
```
