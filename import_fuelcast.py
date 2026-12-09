"""CPS Poseidon 등록·업그레이드. 기존 FuelCast DB를 백업하고 2025년 시간축으로 전환."""
from __future__ import annotations
import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import uuid
from urllib.request import urlopen
from src.fuelcast_engine import DEFAULT_ORIGIN, SHIP_ID, SOURCE_SHA256, SOURCE_URL, TIME_BASIS, finite, time_text, timestamp

ROOT=Path(__file__).resolve().parent
RAW=ROOT/'data/raw_operational/fuelcast/CPS_Poseidon.parquet'
DB=ROOT/'data/fuelcast_poseidon.db'
SCHEMA_VERSION='fuelcast-replay/2.0'

def old_info(target):
    with closing(sqlite3.connect(target.as_uri()+'?mode=ro',uri=True)) as c:
        info=dict(c.execute('SELECT key,value FROM replay_metadata'))
        count=c.execute('SELECT COUNT(*) FROM fuelcast_samples').fetchone()[0]
        if c.execute('PRAGMA quick_check').fetchone()[0]!='ok' or count!=int(info['row_count']):
            raise ValueError('기존 FuelCast DB 무결성 또는 표본 수 오류. 자동 교체하지 않습니다.')
    if info.get('source_sha256')!=SOURCE_SHA256 or info.get('ship_id')!=SHIP_ID:
        raise ValueError('다른 선박·원본의 DB는 교체하지 않습니다.')
    return info

def make_backup(target):
    folder=target.parent/'backups';folder.mkdir(exist_ok=True)
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    backup=folder/(target.stem+'_'+stamp+'_'+uuid.uuid4().hex[:8]+'.db')
    with closing(sqlite3.connect(target.as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(backup)) as dst:src.backup(dst)
    return backup

def import_data(source=RAW,target=DB,origin=DEFAULT_ORIGIN):
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as exc:raise ValueError('python -m pip install pyarrow 를 먼저 실행하세요.') from exc
    source,target=Path(source).resolve(),Path(target).resolve()
    if not source.is_file():raise ValueError(f'원본 파일 없음: {source}')
    digest=hashlib.sha256(source.read_bytes()).hexdigest()
    if digest!=SOURCE_SHA256:raise ValueError('CPS Poseidon 원본 SHA256이 다릅니다.')
    if source==target:raise ValueError('DB와 원본 경로는 달라야 합니다.')
    base=timestamp(origin)
    if base.microsecond:raise ValueError('기준일은 초 단위로 입력하세요.')
    origin=time_text(base)
    previous=old_info(target) if target.exists() else None
    if previous and previous.get('schema_version')==SCHEMA_VERSION and previous.get('display_origin_utc')==origin:
        print(f'기존 DB 재사용: {target} ({previous["row_count"]}행)')
        return {**previous,'path':str(target),'reused':True}
    parquet=pq.ParquetFile(source);fields=parquet.schema_arrow
    if parquet.metadata.num_rows!=105422 or any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',x.name) for x in fields):raise ValueError('원본 행 수·컬럼 오류')
    consumers=[x.name[:-9] for x in fields if x.name.endswith('_FuelType')]
    if len(consumers)!=7:raise ValueError('연료 소비기 구성 오류')
    target.parent.mkdir(parents=True,exist_ok=True)
    temporary=target.with_name(target.name+'.building.'+uuid.uuid4().hex)
    conn=sqlite3.connect(temporary);seen=set();count=0
    try:
        conn.executescript('''
        PRAGMA journal_mode=DELETE;
        CREATE TABLE replay_metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE vessel_particulars(ship_id TEXT PRIMARY KEY,ship_name TEXT,ship_type TEXT,dwt REAL,gt REAL,built_year INTEGER,data_source TEXT,is_simulated INTEGER,time_basis TEXT,source_ref TEXT,display_origin_utc TEXT);
        CREATE TABLE voyage_summary(voyage_id TEXT PRIMARY KEY,ship_id TEXT,departure_port TEXT,arrival_port TEXT,departure_time TEXT,arrival_time TEXT,eu_related INTEGER);
        CREATE TABLE fuelcast_samples(source_index INTEGER PRIMARY KEY,timestamp_utc TEXT NOT NULL UNIQUE,
          sog_ms REAL,stw_ms REAL,heading REAL,total_fuel_kg_s REAL,total_engine_power_w REAL,generator1_rpm REAL,
          fuel_dm_kg_s REAL,fuel_rm180_kg_s REAL,fuel_rm380_kg_s REAL,fuel_unknown_kg_s REAL,
          fuel_classification_complete INTEGER NOT NULL,wind_m_s REAL,wave_height_m REAL,air_temperature_c REAL);
        CREATE VIEW telemetry_timeseries AS SELECT source_index+1 AS log_id,'FUELCAST-CPS-POSEIDON' AS ship_id,timestamp_utc,
          NULL AS latitude,NULL AS longitude,sog_ms*3600.0/1852.0 AS sog,heading,NULL AS me_rpm,NULL AS me_power_kw,
          NULL AS foc_vlsfo_flow_t_h,NULL AS foc_lsmgo_flow_t_h,NULL AS foc_lng_flow_t_h,
          CASE WHEN sog_ms IS NULL OR total_fuel_kg_s IS NULL THEN 1 ELSE 0 END AS data_quality_flag,
          'FUELCAST_PUBLIC_MEASURED' AS data_source,0 AS is_simulated,'DISPLAY_OFFSET' AS time_basis,source_index,
          total_fuel_kg_s*3.6 AS total_fuel_flow_t_h,total_engine_power_w/1000.0 AS total_engine_power_kw,generator1_rpm
          FROM fuelcast_samples;
        ''')
        sqlcols=['source_index INTEGER PRIMARY KEY']
        for x in fields:
            typ='TEXT' if pa.types.is_string(x.type) or pa.types.is_large_string(x.type) else 'INTEGER' if pa.types.is_integer(x.type) else 'REAL'
            sqlcols.append('"'+x.name+'" '+typ)
        conn.execute('CREATE TABLE fuelcast_raw('+','.join(sqlcols)+')')
        conn.execute('INSERT INTO vessel_particulars VALUES(?,?,?,?,?,?,?,?,?,?,?)',(SHIP_ID,'CPS Poseidon','Cruise Passenger Ship',None,70000,None,'FuelCast published anonymized ship',0,TIME_BASIS,SOURCE_URL,origin))
        rawsql='INSERT INTO fuelcast_raw VALUES('+','.join('?' for _ in range(len(fields)+1))+')'
        for batch in parquet.iter_batches(batch_size=5000):
            samples=[];raw=[]
            for r in batch.to_pylist():
                index=r['index']
                if type(index)is not int or index in seen or not 0<=index<105422:raise ValueError('원본 index 오류')
                seen.add(index);groups={'DM':0.,'RM 180':0.,'RM 380':0.,'UNKNOWN':0.};complete=True
                for consumer in consumers:
                    flow=finite(r[consumer+'_MomentaryFuel']);kind=str(r[consumer+'_FuelType'] or '').strip().upper()
                    if flow is None:complete=False;continue
                    if kind not in groups:
                        kind='UNKNOWN'
                        if flow>0:complete=False
                    groups[kind]+=flow
                reported=finite(r['Consumer_Total_MomentaryFuel'])
                if reported is None or abs(sum(groups.values())-reported)>max(1e-7,(reported or 0)*1e-6):complete=False
                def n(name):
                    value=r.get(name)
                    return None if value is None or not math.isfinite(float(value)) else float(value)
                samples.append((index,time_text(base+timedelta(minutes=index*5)),finite(r['Ship_SpeedOverGround']),finite(r['Ship_SpeedThroughWater']),n('Ship_Heading'),reported,finite(r['Consumer_Total_ShaftPower']),finite(r['Consumer_GeneratorEngine1_RotationSpeed']),groups['DM'],groups['RM 180'],groups['RM 380'],groups['UNKNOWN'],int(complete),finite(r['Weather_WindSpeed10M']),finite(r['Weather_WaveHeight']),n('Weather_Temperature2M')))
                values=[None if isinstance(r[x.name],float) and not math.isfinite(r[x.name]) else r[x.name] for x in fields]
                raw.append((index,*values))
            conn.executemany('INSERT INTO fuelcast_samples VALUES('+','.join('?' for _ in range(16))+')',samples)
            conn.executemany(rawsql,raw);count+=len(samples);print(f'등록 {count:,} / 105,422',flush=True)
        if seen!=set(range(105422)):raise ValueError('원본 index 누락')
        last=time_text(base+timedelta(minutes=max(seen)*5))
        try:
            one_year=base.replace(year=base.year+1)
        except ValueError:
            one_year=base.replace(year=base.year+1,day=28)
        default_end=min(timestamp(last),one_year)
        info={'status':'READY','schema_version':SCHEMA_VERSION,'ship_id':SHIP_ID,'time_basis':TIME_BASIS,'display_origin_utc':origin,'row_count':str(count),'first_display_time':origin,'last_display_time':last,'default_start_time':origin,'default_end_time':time_text(default_end),'source_sha256':digest,'source_url':SOURCE_URL,'license':'CC-BY-NC-ND-4.0','actual_operating_dates_known':'false','regulatory_eligible':'false','raw_column_count':str(len(fields))}
        conn.executemany('INSERT INTO replay_metadata VALUES(?,?)',info.items());conn.commit()
        if conn.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('DB 무결성 검사 실패')
    except BaseException:
        conn.close();temporary.unlink(missing_ok=True);raise
    else:conn.close()
    backup=None
    try:
        if previous:
            if old_info(target)!=previous:raise ValueError('구축 중 기존 DB 변경 감지')
            backup=make_backup(target);os.replace(temporary,target)
        else:
            try:
                os.link(temporary,target)
            except OSError as exc:
                if isinstance(exc,FileExistsError):raise
                import shutil
                with target.open('xb') as out,temporary.open('rb') as src_f:shutil.copyfileobj(src_f,out)
    finally:temporary.unlink(missing_ok=True)
    print(f'완료: {target}\n기본 조회: {origin} ~ {info["default_end_time"]}\n원본 전체 종료: {last}')
    if backup:print(f'기존 DB 백업: {backup}')
    return {**info,'path':str(target),'reused':False,'backup':str(backup) if backup else None}

def main():
    p=argparse.ArgumentParser(description='CPS Poseidon 등록 및 기존 DB의 2025년 시간축 전환')
    p.add_argument('--source',default=str(RAW));p.add_argument('--db',default=str(DB));p.add_argument('--origin',default=DEFAULT_ORIGIN);p.add_argument('--download',action='store_true');a=p.parse_args()
    try:
        source=Path(a.source).resolve()
        if not source.exists() and a.download:
            source.parent.mkdir(parents=True,exist_ok=True);temporary=source.with_name(source.name+'.download.'+uuid.uuid4().hex)
            try:
                with urlopen(SOURCE_URL+'/resolve/main/CPS_Poseidon.parquet',timeout=60) as response,temporary.open('xb') as out:
                    import shutil;shutil.copyfileobj(response,out)
                if hashlib.sha256(temporary.read_bytes()).hexdigest()!=SOURCE_SHA256:raise ValueError('다운로드 체크섬 불일치')
                try:
                    os.link(temporary,source)
                except OSError as exc:
                    if isinstance(exc,FileExistsError):raise
                    with source.open('xb') as out,temporary.open('rb') as src_f:shutil.copyfileobj(src_f,out)
            finally:temporary.unlink(missing_ok=True)
        import_data(source,a.db,a.origin);return 0
    except Exception as exc:print(f'ERROR {type(exc).__name__}: {exc}',file=sys.stderr);return 1

if __name__=='__main__':raise SystemExit(main())
