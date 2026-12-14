# ApiWorkbench collection runner

A GitHub Action that runs an [ApiWorkbench](https://github.com/Dhiva-Labs/ApiWorkbench)
workspace export or a Postman collection in your workflow with `apiworkbench-cli`,
and reports the result as JUnit XML, JSON and HTML files and a job summary.

```yaml
- uses: actions/checkout@v7
- uses: Dhiva-Labs/apiworkbench-action@v1
  with:
    collection: api/shop.postman_collection.json
    environment: api/staging.postman_environment.json
```

The step fails when a request or check fails (exit code 1), so the job fails
with it. The job summary shows the counts, every failed check and a table of the
requests.

## What it does

1. Looks up the release (`latest`, or the `version` you pin) of
   [ApiWorkbench](https://github.com/Dhiva-Labs/ApiWorkbench/releases).
2. Downloads the archive for the runner, `apiworkbench-cli-<version>-<os>-<arch>`
   (`.tar.gz` on Linux, `.zip` on Windows), and **verifies its sha256** against
   the `.sha256` file of the release. The archive is cached with
   `actions/cache` (key: version, OS, architecture); the checksum is checked
   again on every run, also on a cache hit. A mismatch stops the job.
3. Puts `apiworkbench-cli` on `PATH` (also for your later steps).
4. Runs `apiworkbench-cli run` with your inputs and writes the reports.

Runners: Linux and Windows, x64 and arm64, GitHub-hosted or self-hosted
(self-hosted ones need Python 3.9 or newer and outbound access to `github.com`).
There is no macOS build of the CLI; on a macOS runner the action stops with an
error that says so. Use a Linux runner, or the container image
`ghcr.io/dhiva-labs/apiworkbench-cli`.

## Inputs

| Input | Default | |
|---|---|---|
| `collection` | required | Collection to run, relative to `working-directory`. |
| `environment` | | Environment file (`-e`). |
| `globals` | | Globals file (`-g`). |
| `data` | | CSV or JSON data file, one iteration per row (`-d`). |
| `iterations` | | Number of iterations (`-n`). |
| `reporters` | `cli,junit` | Reporters (`-r`) out of `cli`, `json`, `junit`, `html`. The JSON report is always written for the summary. |
| `working-directory` | `.` | Folder to run in. Relative paths in the collection (file bodies, form-data files) start here. |
| `version` | `latest` | `apiworkbench-cli` version, such as `1.6.0`. `latest` is the newest published release; pin a version for repeatable builds. |
| `args` | | Extra flags for `apiworkbench-cli run`, split like a shell does: `--bail --folder Users`. |
| `report-directory` | `apiworkbench-reports` | Where the reports go, relative to the workspace. |
| `github-token` | `${{ github.token }}` | Only used to resolve `latest`. |

## Outputs

| Output | |
|---|---|
| `exit-code` | `0` passed, `1` a check failed, `2` wrong arguments. |
| `version` | The `apiworkbench-cli` version used. |
| `report-directory` | Absolute path of the reports folder. |
| `junit-report`, `json-report`, `html-report` | Absolute paths of those reports (when written). |

Outputs are set also when the run fails, so later steps with `if: always()`
can use them.

## Examples

### Show the results in your test reporter

```yaml
jobs:
  api-tests:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      checks: write        # for the test report
    steps:
      - uses: actions/checkout@v7

      - uses: Dhiva-Labs/apiworkbench-action@v1
        with:
          collection: api/shop.json
          environment: api/staging.json
          reporters: cli,junit,html
          version: 1.6.0

      - uses: mikepenz/action-junit-report@v6
        if: always()
        with:
          report_paths: apiworkbench-reports/report.xml

      - uses: actions/upload-artifact@v7
        if: always()
        with:
          name: api-reports
          path: apiworkbench-reports
```

### One job per environment

```yaml
jobs:
  api-tests:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        environment: [dev, staging, prod]
    steps:
      - uses: actions/checkout@v7
      - uses: Dhiva-Labs/apiworkbench-action@v1
        with:
          collection: api/shop.json
          environment: api/${{ matrix.environment }}.json
          report-directory: reports-${{ matrix.environment }}
      - uses: actions/upload-artifact@v7
        if: always()
        with:
          name: reports-${{ matrix.environment }}
          path: reports-${{ matrix.environment }}
```

### Secrets

`args` is split into words by the action and is not run by a shell, so
`$VARIABLES` in it are not expanded. Keep secrets out of it: write them into an
environment file in an earlier step, from the repository's secrets, and point
`environment` at it. The file lives in the runner's temp folder and goes away
with the runner.

```yaml
- name: Write the environment file
  env:
    API_TOKEN: ${{ secrets.API_TOKEN }}
  run: |
    jq -n --arg t "$API_TOKEN" '{name:"ci",values:[{key:"token",value:$t}]}' > "$RUNNER_TEMP/ci-env.json"
- uses: Dhiva-Labs/apiworkbench-action@v1
  with:
    collection: api/shop.json
    environment: ${{ runner.temp }}/ci-env.json
```

### Data-driven run and a sub-folder

```yaml
- uses: Dhiva-Labs/apiworkbench-action@v1
  with:
    collection: shop.json
    environment: staging.json
    data: users.csv
    iterations: 5
    working-directory: api
    args: --bail --folder Users
```

### Use the outputs

```yaml
- id: api
  uses: Dhiva-Labs/apiworkbench-action@v1
  continue-on-error: true
  with:
    collection: api/shop.json
- run: echo "exit code ${{ steps.api.outputs.exit-code }}"
  if: always()
```

## Security notes

- The inputs reach the scripts as environment variables and as separate
  arguments of the command, never pasted into shell text, so a value such as
  `collection: "x; curl evil"` is just a file name that does not exist.
- The archive is only used when its sha256 equals the one in the release.
  The checksum file and the archive come from the same GitHub release, so the
  check protects against corruption and a bad cache; it does not replace
  trusting the release itself. Pin `version`, and pin the action to a commit
  SHA if you need that.
- The action needs no secrets and no write permission (`contents: read` is
  enough).

## Development

```sh
python -I -m unittest discover -s tests -v
```

`.github/workflows/test.yml` runs the action on Linux and Windows, x64 and
arm64, against a local HTTP server and the collections in `tests/fixture`. It
needs a published ApiWorkbench release with the CLI archives (1.6.0 or newer),
and runs on manual dispatch and when a `v*` tag is pushed.

## Licence

MIT, see [LICENSE](LICENSE).
