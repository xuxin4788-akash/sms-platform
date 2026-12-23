#!/usr/bin/env bash
# Run against a disposable database on loopback only. Never pass host env files.
set -euo pipefail
image=${1:?candidate image}
# The full suite generates WAL through the final DROP SCHEMA. Only the
# disposable --staff test database gets additional headroom, never the app.
memory=384m
data_size=200m
if [[ ${2:-} == --staff ]]; then
    memory=640m
    data_size=384m
fi
pg=$(docker run -d --rm --network none --memory "$memory" --cpus 0.6 --tmpfs "/var/lib/postgresql/data:rw,size=$data_size"   -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16-alpine)
trap 'docker stop -t 3 "$pg" >/dev/null || true' EXIT
for i in {1..45}; do
  if docker exec "$pg" pg_isready -h 127.0.0.1 -U postgres >/dev/null; then break; fi
  sleep 1
done
docker exec "$pg" pg_isready -h 127.0.0.1 -U postgres
cases=(test_ses_policy test_email_policy test_mail_billing_policy test_group_lead_policy
  test_role_menu_policy test_access_policy test_business_policy test_work_watch test_watch_accuracy test_team_clock test_sms_charge_policy)
if [[ ${2:-} != --baseline ]]; then
  if [[ ${2:-} == --staff ]]; then
    cases+=(test_sms_carrier_policy test_sms_review_policy test_sms_route_billing_policy test_employee_sms_route_policy test_filter_consistency
      test_voice_methods test_voice_reports_audit test_agent_extensions_policy test_extension_keys_policy test_extension_policy test_infinity_policy
      test_module_boundaries test_contact_page_policy test_activity_policy test_agent_scope_regression test_timezone_audit test_watch_touch_policy test_cli_policy test_job_runner_policy test_team_scale_policy
      test_provider_policy test_security_policy test_database_policy test_staff_documents_policy test_staff_policy test_staff_onboarding_policy test_staff_attachments_policy test_staff_release_policy test_cases_import_policy test_payroll_policy)
  fi
  cases+=(test_email_frequency_policy test_report_speed_policy test_report_refresh_policy test_watch_performance)
  # Copy only tracked candidate files from the image, never the server directory.
  docker run --rm --network none "$image" tar -cf - tests static templates |
    docker run -i --rm --network none --memory 384m --cpus 1 -w /tmp/qa node:22-alpine       sh -ec 'tar -xf - && node --check static/js/app.js && node --test tests/test_*.js'
fi
docker run --rm --network "container:$pg" --memory 768m --cpus 1   -e APP_ENVIRONMENT=test -e TEST_POSTGRES_URL=postgresql://postgres@127.0.0.1:5432/postgres   -e AWS_EC2_METADATA_DISABLED=true -e PYTHONPATH=/app:/app/tests   "$image" python -B -m unittest -v "${cases[@]}"
