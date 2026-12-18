#!/usr/bin/env bash
# Ejecuta las pruebas de extremo a extremo contra un router Cisco simulado.
# Uso (desde la raíz del repositorio, con las dependencias instaladas):  bash tests/run-tests.sh [python]
set -euo pipefail
PY=${1:-python3}
ROOT=$(cd "$(dirname "$0")/.." && pwd)
WORK=$(mktemp -d)
export NCM_DATA_DIR=$WORK/data NCM_KEY_FILE=$WORK/data/secret.key NCM_SYSLOG_PORT=5514 NCM_FW_CHECK_NEW=0
export NCM_LICENSE_URL=http://127.0.0.1:9  # las pruebas nunca llaman a comunidad.opennccm.com
export NCM_USO_URL=http://127.0.0.1:9/api/uso/aviso  # ni envían la estadística de uso
export PYTHONUNBUFFERED=1   # que el registro de la aplicación quede completo si algo falla
mkdir -p "$NCM_DATA_DIR"
cd "$ROOT"
cleanup() { kill "${APP_PID:-}" "${DEV_PID:-}" "${DEV2_PID:-}" 2>/dev/null || true; }
trap cleanup EXIT

"$PY" -c "import sys; sys.path.insert(0,'.'); from app.cli import main; sys.argv=['x','create-admin','admin','Admin12345']; main(); sys.argv=['x','seed']; main()"
"$PY" tests/fakedev.py 2222 > "$WORK/fakedev.log" 2>&1 & DEV_PID=$!
"$PY" tests/fakedev.py 2223 --legacy > "$WORK/fakedev-legacy.log" 2>&1 & DEV2_PID=$!  # solo ssh-rsa / kex SHA-1
"$PY" -m uvicorn app.main:app --host 127.0.0.1 --port 8000 > "$WORK/app.log" 2>&1 & APP_PID=$!
for _ in $(seq 1 30); do curl -fsS http://127.0.0.1:8000/healthz >/dev/null 2>&1 && break; sleep 1; done

status=0
for t in e2e e2e_syslog e2e2 e2e_window e2e_users e2e_perms e2e_legacy e2e_enable e2e_edge e2e_sched e2e_panel e2e_console e2e_console2 unit_console unit_nettools e2e_security e2e_oidc e2e_donate e2e_fwupdates e2e_examples e2e_remember e2e_nvdkey e2e_pager e2e_shells e2e_i18n unit_i18n unit_fastpath unit_inventory unit_vendors unit_contrast unit_syslog unit_extauth unit_nvd unit_packs unit_fwupdates unit_remember unit_volatile unit_donate unit_ubuntu_driver e2e_ux e2e_zabbix e2e_zbxcorr unit_rollback_vendor e2e_swos e2e_keymismatch unit_topology e2e_topology unit_gitmask e2e_git unit_ipam e2e_ipam e2e_api e2e_fwvendor unit_ports unit_ports_vendors unit_chassis e2e_ports e2e_restore e2e_mobile unit_sysrestore unit_watchguard unit_fireware_web unit_fxi e2e_kb e2e_support e2e_credview unit_cmdref unit_impact e2e_impact unit_macfind e2e_macfind e2e_favorites e2e_nbwatch e2e_refconfig e2e_romon_ip e2e_maplayout unit_prompt unit_refconfig unit_vendorlogos unit_zte unit_ubnt unit_recipes unit_fwverify unit_ros_progress unit_backup_lock unit_connect_retry unit_db_pool unit_backup_retry unit_mapreport unit_bulkbackup unit_lab_multi e2e_disabled e2e_retire e2e_mobile_app e2e_fwtag unit_wrappers unit_junos_commit unit_cisco_lab unit_junos_denied unit_junos_ports unit_perms unit_zte_olt_ports unit_zte_olt_serial unit_autofix e2e_autofix unit_fwmass unit_console_secret e2e_devlist unit_backup_cut unit_licencia unit_promod e2e_pro unit_uso e2e_uso unit_pruebas unit_remote_backup unit_offline_retry unit_tmsg unit_fullcopy unit_units unit_curso245 e2e_curso245 unit_slot_vacia unit_cnpilot unit_autoadd unit_devhealth unit_pwrotate; do
  echo "=================== $t ==================="
  if ! "$PY" "tests/$t.py"; then status=1; fi
done
if [[ $status -ne 0 ]]; then
  echo "--- app.log (respaldos, cambios, reversiones, errores) ---"
  grep -E "opennccm|ERROR|Traceback|Error" "$WORK/app.log" | tail -n 150 || true
  echo "--- eventos ---"
  "$PY" - <<'PY'
import sys; sys.path.insert(0, ".")
from app.db import Event, SessionLocal, select
with SessionLocal() as db:
    for e in db.scalars(select(Event).order_by(Event.id)):
        print(e.created_at, e.severity, e.category, "|", e.message.splitlines()[0][:150])
PY
fi
exit $status
