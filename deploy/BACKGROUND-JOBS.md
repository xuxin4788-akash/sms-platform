# Dedicated jobs on one Compose host

The default (1) retains legacy in-process threads until a manual cutover.
For production use ENABLE_IN_PROCESS_WORKERS=0 and the supplied systemd
unit together. Zero alone stops delivery, recovery and maintenance.
The separate sms-work-watch scanner and Infinity timer are unchanged.

## Manual switch

* In a quiet window verify the backup, empty queues, paused mail, the installed
  billing rule version and unchanged keys and SES mounts. Do not start a
  candidate on a mismatched billing version. The existing startup job can
  recompute history when its version fence differs.
* Retain the previous image and configuration. Set ENABLE_IN_PROCESS_WORKERS=0
  in the Compose environment. Recreate the web application with the reviewed
  image and runtime override. Verify SMS_DB_MODE=runtime and that all web
  processes have the new flag before starting the service.
* Install deploy/sms-worker.service under /etc/systemd/system on the standard
  /opt/sms-platform host. Reload systemd and enable and start sms-worker.service.
  The unit uses the app service with the same runtime credentials, mounts and
  code. Its independent connection pool defaults to four slots. Keep the shared
  app-logs volume and WATCH_STATE_DIR. Never run a second scheduler on another
  host. The file lease only coordinates containers sharing that filesystem.
* Check bash deploy/verify-release.sh HEAD and the service journal. Confirm one
  sms-platform-worker, unchanged app and worker image IDs, and no pending queue
  growth. The worker starts five periodic jobs and one version-fenced startup
  check. It removes expired stats_cache entries after one minute and every
  fifteen minutes thereafter. Existing sms_runtime grants suffice.
* At subsequent releases stop the worker before switching images and restart
  it after the web container is ready. Compose up of app alone does not update
  a one-off container. SIGTERM and SIGINT wake idle loops immediately. Allow
  in-flight work to finish before the 120-second Docker stop timeout.

## Rollback

Stop and disable sms-worker.service first. Confirm its container is gone.
Restore the prior image and matching configuration, including legacy mode 1,
then recreate web and verify the original delivery paths. Do not revert data,
credentials or billing versions. No schema migration is part of this change.
