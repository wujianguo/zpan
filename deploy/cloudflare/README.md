# Personal Cloudflare production deployment

Production is the existing zpan Worker at https://pan.apphub.work. The source
snapshot is upstream v2.10.2, commit 4b50b26fee2f84812d2533048df449fe6e62349f;
upstream.json records that immutable origin. Future upgrades must review and
import a specific release commit. Deployment never resolves upstream latest.

A push to main triggers Deploy, which calls deploy-cloudflare.yml. All dependency
installation, quality checks, unit/integration/Workers tests, browser tests,
builds, database migrations and deployment run on GitHub Actions. Do not run
those commands on the owner's computers. The workflow builds its triggering
fork commit and publishes that commit, upstream tag and source commit in the
static /deployment.json provenance marker.

The checked-in root wrangler.toml remains the upstream configuration for tests
with simulated bindings. The deployment job copies production.toml to the root
before building. This production configuration:

- reuses the original D1 ID, avatar R2 bucket, archive queue and custom domain;
- retains memory caching, since production had no distributed cache binding;
- retains the EMAIL binding, existing authentication and avatar URL secrets;
- never creates a replacement database/bucket/queue or rewrites secrets;
- adds the current upstream download hub and native WebDAV rate limiter;
- retains four Cron triggers, omitting hourly stats and instance telemetry to
  respect the historical account-wide five-trigger budget;
- keeps the existing log/tracing configuration and workers.dev/preview settings.

Production settings in D1, including open signup and disabled captcha, are not
changed by this workflow. Existing /dav/ access stays in place: the upstream
domain-reconciliation script is intentionally not run, and no dav subdomain or
zone rewrite rules are provisioned.

Before migrations, production.py verifies resource identities, saves the active
Worker deployment/binding metadata and a fresh D1 Time Travel bookmark, and
uploads them in the zpan-before-RUN_ID Actions artifact. It checks the pending
legacy table-removal migrations for populated tables and refuses to delete
existing legacy scraper settings/jobs. It reads aggregate row counts and
migration/schema metadata only, never file contents or secret values.

After deployment it verifies the exact build marker, current Worker deployment,
original resources, completed migrations, preserved row counts and public auth
settings, SPA assets, health, and anonymous instance/WebDAV authentication
boundaries. Sanitized results are saved in zpan-production-RUN_ID.

Time Travel bookmarks refer to Cloudflare's existing finite recovery window;
artifact retention does not extend database retention. Rollback across schema
changes may require both the recorded old Worker version and a database restore.
A database restore discards writes after the restore point, so inspect the
impact and obtain confirmation before restoring data. Never reset the database,
delete storage objects, or export the database into this public repository.

The Actions browser suite uses isolated local Workers and fake S3/Cloud services
on GitHub runners. Production verification does not sign in, list private files,
upload/download personal files, create shares, or send email. An owner-assisted
signed-in file round trip remains a separate acceptance step.
