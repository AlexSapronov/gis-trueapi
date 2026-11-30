"""Run once with both Linux services stopped; no network or paid operations."""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from dotenv import dotenv_values
from warehouse_store import WarehouseStore
from warehouse_division.migration import import_state


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--km-root',default='/opt/km-split')
    parser.add_argument('--gis-root',default='/opt/gis-trueapi')
    args=parser.parse_args()
    for service in ('km-split.service','gis-trueapi.service'):
        check=subprocess.run(['systemctl','is-active','--quiet',service],capture_output=True)
        if check.returncode==0:raise ValueError('Перед импортом остановите '+service)
        if check.returncode!=3:raise ValueError('Не удалось подтвердить остановку '+service)
    km_root=Path(args.km_root).resolve();gis_root=Path(args.gis_root).resolve()
    km_env=dotenv_values(km_root/'.env');gis_env=dotenv_values(gis_root/'.env')
    source=Path(km_env.get('SPLIT_DATA') or 'data')
    if not source.is_absolute():source=km_root/source
    target=Path(gis_env.get('WAREHOUSE_DB') or 'data/warehouse.sqlite3')
    if not target.is_absolute():target=gis_root/target
    if not target.is_file():raise ValueError('База GIS не найдена: '+str(target))
    ownership=target.stat()
    try:
        warehouse=WarehouseStore(target)
        summary=import_state(source,warehouse,'demo' if gis_env.get('GIS_MODE')=='mock' else 'live')
        print('Перенос разделений в GIS выполнен; значения токенов не выводятся.')
        print(json.dumps(summary,ensure_ascii=False))
    finally:
        if os.geteuid()==0:
            for path in (target,Path(str(target)+'-wal'),Path(str(target)+'-shm')):
                if path.exists():os.chown(path,ownership.st_uid,ownership.st_gid)


if __name__=='__main__':
    try:main()
    except (ValueError,OSError) as exc:
        print('Импорт остановлен: '+str(exc),file=sys.stderr)
        sys.exit(1)
