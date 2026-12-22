"""Actions-only production guardrails; never reads file/object or secret values."""
import datetime
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

DB = "926061a6-722d-48e2-9697-b33e930bfb48"
QUEUE = "563080a2a4664e25bf532f5e904c5569"
ORIGIN = "https://pan.apphub.work"
RECOVERY = Path(os.environ.get("ZPAN_RECOVERY_DIR", ".production-recovery"))
LOCK = json.loads(Path("deploy/cloudflare/upstream.json").read_text())


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def api(path, body=None):
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    request = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/accounts/{account}/{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"],
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Cloudflare {path}: HTTP {error.code}; response omitted") from None
    require(payload.get("success"), f"Cloudflare {path}: unsuccessful response")
    return payload["result"]


def sql(statement):
    result = api(f"d1/database/{DB}/query", {"sql": statement})
    require(all(item.get("success") for item in result), "D1 read-only metadata query failed")
    return [row for item in result for row in item.get("results", [])]


def public(path, method="GET"):
    request = urllib.request.Request(
        ORIGIN + path, method=method, headers={
            "User-Agent": "zpan-production-verifier/1.0",
            "Cache-Control": "no-cache",
        },
    )
    try:
        response = urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, response.read()


def public_config():
    # A unique query avoids a pre-deployment response cached by the CDN.
    observed = datetime.datetime.now(datetime.timezone.utc).timestamp()
    status, _, body = public(f"/api/configz?deployment_check={observed}")
    require(status == 200, f"Public configuration is unavailable: HTTP {status}")
    config = json.loads(body)
    return {"auth": config["auth"], "services": config["services"]}


def metadata():
    settings = api("workers/scripts/zpan/settings")
    fields = ("name", "type", "id", "database_id", "namespace_id", "bucket_name", "queue_name")
    bindings = [{key: b[key] for key in fields if key in b} for b in settings["bindings"]]
    by_name = {b["name"]: b for b in bindings}
    require(by_name["DB"].get("id", by_name["DB"].get("database_id")) == DB, "Unexpected production D1 binding")
    require(by_name["PUBLIC_IMAGES"]["bucket_name"] == "zpan-public-images", "Unexpected avatar bucket")
    require(by_name["ARCHIVE_QUEUE"]["queue_name"] == "zpan-archive-jobs", "Unexpected archive queue")
    for name in ("BETTER_AUTH_SECRET", "PUBLIC_IMAGES_URL"):
        require(by_name.get(name, {}).get("type") == "secret_text", f"Missing existing secret binding: {name}")
    domains = [d for d in api("workers/domains") if d.get("hostname") == "pan.apphub.work"]
    require(len(domains) == 1 and domains[0]["service"] == "zpan", "Production custom domain is not attached to zpan")
    database = api(f"d1/database/{DB}")
    require(database["name"] == "zpan-db", "Unexpected D1 database name")
    bucket = api("r2/buckets/zpan-public-images")
    queue = api(f"queues/{QUEUE}")
    require(queue["queue_name"] == "zpan-archive-jobs", "Unexpected queue ID")
    deployments = api("workers/scripts/zpan/deployments")["deployments"]
    deployment = deployments[0]
    counts = sql(
        "SELECT (SELECT COUNT(*) FROM matters) AS file_metadata_rows, "
        "(SELECT COUNT(*) FROM storages) AS storage_rows, "
        "(SELECT COUNT(*) FROM account) AS account_rows, "
        "(SELECT COUNT(*) FROM user) AS user_rows, "
        "(SELECT COUNT(*) FROM shares) AS share_rows"
    )[0]
    return {
        "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "bindings": bindings,
        "custom_domain": {k: domains[0].get(k) for k in ("hostname", "service", "zone_id")},
        "deployment": {k: deployment.get(k) for k in ("id", "versions", "created_on")},
        "d1": {k: database.get(k) for k in ("uuid", "name", "num_tables", "file_size")},
        "r2": {k: bucket.get(k) for k in ("name", "location", "creation_date")},
        "queue": {k: queue.get(k) for k in ("queue_id", "queue_name", "producers_total_count", "consumers_total_count")},
        "schedules": api("workers/scripts/zpan/schedules"),
        "row_counts": counts,
        "public_config": public_config(),
    }


def write(name, data):
    RECOVERY.mkdir(parents=True, exist_ok=True)
    (RECOVERY / name).write_text(json.dumps(data, indent=2) + "\n")


def preflight():
    snapshot = metadata()
    snapshot["d1_bookmark"] = api(f"d1/database/{DB}/time_travel/bookmark")["bookmark"]
    write("before.json", snapshot)
    applied = {row["name"] for row in sql("SELECT name FROM d1_migrations")}
    tables = {row["name"] for row in sql("SELECT name FROM sqlite_master WHERE type = 'table'")}
    destructive = {
        "0102_drop-media-scrapes.sql": ("media_scrapes",),
        "0108_torrents-rework.sql": ("torrent_cache_configs", "torrent_extra_objects", "torrent_files"),
        "0110_workspace-torrents.sql": ("stremthru_links",),
    }
    for migration, names in destructive.items():
        if migration not in applied:
            for name in names:
                if name in tables:
                    count = sql(f"SELECT COUNT(*) AS n FROM `{name}`")[0]["n"]
                    require(count == 0, f"Refusing to drop populated legacy table: {name}")
    if "0103_remove-media-scraper-data.sql" not in applied:
        count = sql(
            "SELECT (SELECT COUNT(*) FROM system_options WHERE key IN "
            "('media_scraper_tmdb_access_token','media_scraper_language')) + "
            "(SELECT COUNT(*) FROM background_jobs WHERE type = 'media_library_scrape') AS n"
        )[0]["n"]
        require(count == 0, "Refusing to delete existing legacy media settings/jobs")
    snapshot["applied_migrations"] = sorted(applied)
    snapshot["pending_migrations"] = sorted(p.name for p in Path("migrations").glob("*.sql") if p.name not in applied)
    write("before.json", snapshot)
    print("Existing production resources verified; D1 recovery bookmark saved; migration data guards passed.")


def marker():
    require(json.loads(Path("package.json").read_text())["version"] == LOCK["version"], "Source version differs from release lock")
    data = {**LOCK, "deploymentCommit": os.environ["GITHUB_SHA"], "run": os.environ["GITHUB_RUN_ID"]}
    Path("public/deployment.json").write_text(json.dumps(data) + "\n")
    print("Build provenance marker prepared for " + data["deploymentCommit"])


def postflight():
    before = json.loads((RECOVERY / "before.json").read_text())
    after = metadata()
    for name, count in before["row_counts"].items():
        require(after["row_counts"][name] >= count, f"Production row count decreased: {name}")
    require(after["public_config"]["auth"] == before["public_config"]["auth"], "Public authentication settings changed")
    require(
        after["public_config"]["services"]["webdav"] == before["public_config"]["services"]["webdav"],
        "Public WebDAV settings changed",
    )
    # New release capabilities can extend services; require the current route
    # shape as well as unchanged user settings, rather than accepting old JSON.
    require(after["public_config"]["services"].get("archive", {}).get("enabled") is True, "Current archive capability missing")
    expected = json.loads(Path("public/deployment.json").read_text())
    status, _, body = public("/deployment.json")
    require(status == 200 and json.loads(body) == expected, "Production build provenance mismatch")
    status, _, body = public("/api/health")
    require(status == 200 and json.loads(body).get("status") == "ok", "Production health check failed")
    status, _, body = public("/")
    require(status == 200 and b"ZPan" in body, "Production SPA failed")
    assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', body.decode())
    require(bool(assets), "SPA asset references missing")
    for asset in assets:
        require(public(asset, "HEAD")[0] == 200, "Production asset failed: " + asset)
    require(public("/api/site/instance")[0] == 401, "Instance API authentication boundary changed")
    status, headers, _ = public("/dav/", "HEAD")
    require(status == 401 and "ZPan WebDAV" in headers.get("WWW-Authenticate", ""), "WebDAV authentication boundary changed")
    applied = {row["name"] for row in sql("SELECT name FROM d1_migrations")}
    require(all(p.name in applied for p in Path("migrations").glob("*.sql")), "Production migrations are incomplete")
    after["build"] = expected
    after["verified_assets"] = assets
    write("after.json", after)
    print("Production provenance, resources, row counts, auth settings, migrations and public smoke checks passed.")
    print(json.dumps({"build": expected, "deployment": after["deployment"]}))


if __name__ == "__main__":
    {"preflight": preflight, "marker": marker, "postflight": postflight}[sys.argv[1]]()
