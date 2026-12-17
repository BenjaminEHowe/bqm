# thinkbroadband BQM

The Python job downloads each configured share CSV, validates its structure and date, archives the original bytes to S3, and imports the readings into MySQL. A second command accepts an existing history export.

The PHP dashboard reads the same database and displays daily, weekly and monthly latency and packet-loss charts.

[Set up the collector](#set-up-mysql-and-the-collector) · [Install the dashboard](#install-the-dashboard-on-directadmin)

## Set up MySQL and the collector

The collector setup uses `schema.sql`, `bqm_collect.py` and `requirements.txt` from the project outputs.

1. Create a database in DirectAdmin and run `schema.sql` there. Use InnoDB and give the collector account SELECT, INSERT and UPDATE on these tables. Keep the collector files, environment file and spool outside the site’s public document root.
2. Add one row for each **Share CSV for Yesterday** URL. Use a distinct name for each probe source you collect. Generate a fresh ULID for each row with `python3 bqm_collect.py new-id` and paste it in place of the example ID. Set `collect_from` to the first date you expect this collector to cover. If you're starting today with no backfill, that's yesterday's date. [ULID specification](https://github.com/ulid/spec)

   ```sql
   INSERT INTO bqms (id, name, csv_url, source_timezone, collect_from)
   VALUES ('01ARZ3NDEKTSV4RRFFQ69G5FAV', 'Home (London)',
           'PASTE_THE_SHARE_CSV_URL', 'Europe/London', '2026-12-15');
   ```

   `source_timezone` describes timestamps without an explicit offset in that feed. Verify it with a summer or clock-change export. The December example shared in this conversation doesn't distinguish UTC from UK local time. The collector checks the UK publication schedule independently of this setting. Rename monitors by updating `name` and pause collection by setting `enabled = FALSE`. Keep the ID stable and keep a copy of the registry with your database backups.
3. Install the dependencies with Python 3.9 or newer on the host.

   ```sh
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   ```

   On Python 3.9, pip selects a compatible Boto3 release. AWS ended support for Python 3.9 in newer Boto3 releases. [Boto3 Python support](https://pypi.org/project/boto3/)

   If creating the environment fails at `ensurepip` on Python 3.9, rerun it with `--without-pip` and install pip from the Python Packaging Authority's 3.9 bootstrap. This works in the existing `.venv` directory. [pip installation documentation](https://pip.pypa.io/en/stable/installation/#get-pip-py)

   ```sh
   python3 -m venv --without-pip .venv &&
   curl -fsSL https://bootstrap.pypa.io/pip/3.9/get-pip.py -o .venv/get-pip.py &&
   .venv/bin/python .venv/get-pip.py &&
   .venv/bin/python -m pip install -r requirements.txt
   ```

   If your host has an older system Python, use uv to download Python 3.12 and create a separate environment. Run these commands from the collector directory. They install the tools and interpreter inside that directory. [Installing managed Python with uv](https://docs.astral.sh/uv/guides/install-python/)

   ```sh
   mkdir -p .bqm-tools &&
   curl -fsSL https://astral.sh/uv/install.sh -o .bqm-tools/uv-install.sh &&
   UV_UNMANAGED_INSTALL="$PWD/.bqm-tools" sh .bqm-tools/uv-install.sh &&
   UV_CONCURRENT_INSTALLS=1 UV_CONCURRENT_CACHE_READS=1 \
   UV_CACHE_DIR="$PWD/.bqm-tools/cache" UV_PYTHON_INSTALL_DIR="$PWD/.bqm-tools/python" \
     .bqm-tools/uv venv --managed-python --python 3.12 .venv312 &&
   UV_CONCURRENT_INSTALLS=1 UV_CONCURRENT_CACHE_READS=1 \
   UV_CACHE_DIR="$PWD/.bqm-tools/cache" \
     .bqm-tools/uv pip install --python .venv312/bin/python -r requirements.txt &&
   .venv312/bin/python --version
   ```

   These concurrency settings limit uv's install and cache workers on shared hosting. If uv previously stopped partway through creating `.venv312`, rerun the two uv commands with `--allow-existing` on the `uv venv` command to reuse that directory. Use `.venv312/bin/python` in the collector commands below. [uv concurrency settings](https://docs.astral.sh/uv/reference/environment/#uv_concurrent_installs)

4. Create a private, dedicated S3 bucket and configure standard AWS SDK credentials for the account that runs Cron. Grant `s3:ListBucket` on the bucket and `s3:GetObject` and `s3:PutObject` on its objects. A bucket using a customer-managed KMS key also needs corresponding KMS permissions. [Boto3 credentials](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html)
5. Create a shell-readable file such as `collector.env` with owner-only permissions. Single-quote literal values with shell metacharacters. Use the same absolute spool path for all runs.

   ```sh
   BQM_DB_HOST=localhost
   BQM_DB_PORT=3306
   # BQM_DB_SOCKET='/path/to/mysql.sock'  # For a local Unix socket, if needed.
   BQM_DB_NAME='account_bqm'
   BQM_DB_USER='account_bqm'
   BQM_DB_PASSWORD='replace-with-your-password'
   BQM_S3_BUCKET='your-bucket'
   # BQM_S3_ENDPOINT_URL='https://s3.storage-provider.example'
   # BQM_S3_ADDRESSING_STYLE='path'
   BQM_SPOOL_DIR='/home/account/bqm/spool'
   AWS_DEFAULT_REGION='eu-west-2'
   # Uncomment these for access keys issued by your S3 provider.
   # AWS_ACCESS_KEY_ID='your-access-key-id'
   # AWS_SECRET_ACCESS_KEY='your-secret-access-key'
   # AWS_SESSION_TOKEN='your-session-token'  # Temporary credentials only.
   # AWS_PROFILE='bqm-collector'  # If using a named AWS profile.
   ```

   Object keys start with the monitor ULID, for example `01ARZ3NDEKTSV4RRFFQ69G5FAV/daily/2026-12-15.csv` and `01ARZ3NDEKTSV4RRFFQ69G5FAV/backfill/<sha256>.csv`.

   For path-style S3, set `BQM_S3_ADDRESSING_STYLE='path'` and use your provider's base S3 API URL as `BQM_S3_ENDPOINT_URL`. Supply the bucket separately with `BQM_S3_BUCKET`. Requests then use `https://endpoint/bucket/key`. Use the signing region specified by the provider. The archive requires ListObjectsV2, GetObject and PutObject with an SHA-256 checksum and the `If-None-Match: *` condition. [Botocore addressing styles](https://docs.aws.amazon.com/botocore/latest/reference/config.html) · [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html)

## Schedule and run

Run the following command manually once, then use it in DirectAdmin Cron. Replace the directory with the absolute path on your server.

```sh
cd /home/account/bqm && set -a && . ./collector.env && set +a && .venv/bin/python bqm_collect.py collect
```

Set minute `0` and hours `3,9,15,21` if the cron scheduler uses UK local time. The later runs retry failures on the same day. If your scheduler uses another timezone, choose hours inside the UK download window of 00:30 through the end of the day. The script calculates the publication date in `Europe/London`. Cron needs a way to surface output, such as its configured email or your existing job logging. Exit status 1 means a failed import, a missing date, or incomplete coverage.

Routine runs log import results and problems. For troubleshooting, add `--verbose` before the subcommand to see each operation. You can bound a diagnostic run on Linux with the command below. Exit status 124 means the process reached the time limit. Use the venv path you installed.

```sh
set -a && . ./collector.env && set +a &&
timeout --kill-after=10s 3m .venv312/bin/python bqm_collect.py --verbose collect
```

For a date the rolling share URL can no longer supply, download the BQM’s CSV from **Details & History**, load the same environment, and run the backfill command with the BQM's ULID.

```sh
cd /home/account/bqm && set -a && . ./collector.env && set +a && .venv/bin/python bqm_collect.py backfill 01ARZ3NDEKTSV4RRFFQ69G5FAV /path/to/history.csv
```

The backfill command archives the original file under its SHA-256 and processes each date in its own transaction. Rerun the same command to resume. If the local file is gone, retrieve it from the S3 key logged by the backfill command. It can fill dates already partly covered by the daily feed. An overlapping value that differs from a stored reading is reported for review. The historical export can also fill in a previously unavailable rejected-poll count. The CSV size limits are 2 MiB per daily file and 64 MiB per history file.

## Recovery and date handling

- **An upload fails.** The original download stays in the spool. Any later run can upload it, including after the share link rolls forward.
- **An import fails after upload.** The next run replays the S3 object. The archive is write-once at its daily key using an S3 conditional write. MySQL commits the readings and the day's import record together. [S3 conditional writes](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes.html)
- **No file was collected before the link rolled forward.** The job logs the missing date ranges. Use the history command when thinkbroadband can supply those dates. Imported partial days are visible in `bqm_import_days` where `sample_count < expected_count`. [thinkbroadband historical and daily exports](https://www.thinkbroadband.com/news/new-features-broadband-quality-monitor-bqm)
- **The clocks change.** The script uses the export timezone to calculate day boundaries and uses a CSV timestamp’s explicit offset when available. It resolves repeated local times using row order and the 100-second cadence if there is exactly one valid UTC sequence. UK spring, regular and autumn days expect 828, 864 and 900 samples respectively. Unresolvable files stay in S3 for recovery from a corrected export. [thinkbroadband clock-change discussion](https://forums.thinkbroadband.com/bqm/4791015-missing-data-early-sunday-morning.html?fpart=all)

The database preserves sent, lost and optional rejected poll counts and all three latency columns in nanoseconds. `Score` is retained in the original S3 file.

## Install the dashboard on DirectAdmin

The dashboard ZIP is for an existing BQM database. If you are setting up the database for the first time, follow the collector setup above.

1. Select PHP 8.1 or newer with the PDO MySQL extension enabled.
2. Upload the contents of the packaged **public_html/** directory to your domain's **public_html/**. Keep the files together in that directory.
3. Copy the [dashboard config template](dashboard/bqm-dashboard-config.example.php) to **bqm-dashboard-config.php** in the domain directory immediately above the document root. For example, if the document root is **/home/account/domains/example.com/public_html**, put the config in **/home/account/domains/example.com/bqm-dashboard-config.php**. Fill in the MySQL credentials for the BQM database. Give the PHP account read access to the config and use a database user with SELECT access to **bqms** and **bqm_readings**. For a custom config location, set **BQM_DASHBOARD_CONFIG** in PHP's environment to the absolute path.
4. Open the domain's root URL. Use the site's usual access controls if the graphs are private.

The dashboard queries by `bqm_id` and a half-open range on `sampled_at_utc`. Its display timezone defaults to **Europe/London** and sets calendar boundaries and labels independently of the collector's source timezone. Chart.js is bundled locally, so the browser loads the dashboard and charts from the same site.

### Reading the graphs

- A **daily** view shows the original readings. A **weekly** view groups readings into 15-minute intervals for Monday through Sunday. A **monthly** view groups readings into hourly intervals for the selected calendar month.
- The latency line is the mean of the available per-interval averages. The band spans the lowest minimum to the highest maximum. Intervals with no successful replies have no latency measurement.
- Packet-loss bars divide total lost polls by total sent polls. In weekly and monthly views, a separate dot marks the worst original interval when it exceeds the bar's value. Missing readings are displayed as gaps.

Use the browser’s Print command to print the selected period. The monitor heading, summary and both charts fit on one A4 landscape page without a page background fill.
