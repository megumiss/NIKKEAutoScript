"""按实例记录调度器实际执行的任务，并为总览页提供当日摘要。"""

import json
import uuid
from datetime import datetime
from pathlib import Path

from filelock import FileLock

from module.config.atomicwrites import atomic_write
from module.logger import logger

MAX_RECORDS = 500
SUMMARY_RECORDS = 20
FINISHED_STATUSES = ('success', 'failed', 'skipped', 'interrupted')


def _history_path(config_name):
    """返回实例执行记录路径；实例目录在重命名时由现有资源迁移流程一并处理。"""
    return Path('./data') / config_name / 'execution_history.json'


def _now():
    """返回带本地时区偏移的 ISO 时间，供跨进程持久化及壳层按本地日期展示。"""
    return datetime.now().astimezone()


def _read_records(path):
    """读取记录数组；文件不存在或内容损坏时返回空数组，不让历史数据影响任务执行。"""
    try:
        with path.open('r', encoding='utf-8') as file:
            payload = json.load(file)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        logger.warning(f'Unable to read execution history {path}: {exc}')
        return []
    if not isinstance(payload, dict) or not isinstance(payload.get('records'), list):
        return []
    return [record for record in payload['records'] if isinstance(record, dict)]


def _write_records(path, records):
    """由持锁调用方原子写入记录，并仅保留每个实例最近 500 次执行。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_write(str(path), overwrite=True, encoding='utf-8', newline='') as file:
        json.dump({'version': 1, 'records': records[-MAX_RECORDS:]}, file, ensure_ascii=False, indent=2)


def start_execution(config_name, task):
    """记录一次实际进入执行的任务并返回尝试编号；写入失败时返回空字符串且继续执行任务。"""
    attempt_id = uuid.uuid4().hex
    path = _history_path(config_name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(f'{path}.lock'):
            records = _read_records(path)
            records.append({
                'id': attempt_id,
                'task': str(task)[:100],
                'status': 'running',
                'started_at': _now().isoformat(timespec='milliseconds'),
                'ended_at': None,
                'duration_seconds': None,
                'reason': '',
            })
            _write_records(path, records)
    except OSError as exc:
        logger.warning(f'Unable to record task start for "{config_name}": {exc}')
        return ''
    return attempt_id


def finish_execution(config_name, attempt_id, status, reason=''):
    """结束已在调度器登记的任务尝试；状态仅允许成功、失败或跳过，未知尝试编号直接忽略。"""
    if not attempt_id or status not in ('success', 'failed', 'skipped'):
        return
    path = _history_path(config_name)
    try:
        with FileLock(f'{path}.lock'):
            records = _read_records(path)
            record = next((item for item in records if item.get('id') == attempt_id), None)
            if record is None:
                return
            ended = _now()
            started = datetime.fromisoformat(str(record.get('started_at', '')))
            record.update({
                'status': status,
                'ended_at': ended.isoformat(timespec='milliseconds'),
                'duration_seconds': max(0, round((ended - started).total_seconds(), 3)),
                'reason': str(reason)[:200],
            })
            _write_records(path, records)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning(f'Unable to record task result for "{config_name}": {exc}')


def skip_execution(config_name, task, reason):
    """记录调度器明确跳过的任务；跳过记录有开始和结束时间，不计为成功。"""
    attempt_id = start_execution(config_name, task)
    finish_execution(config_name, attempt_id, 'skipped', reason)


def _timestamp(record):
    """解析记录开始时间用于排序和按日本地日期筛选；无效时间返回 0。"""
    try:
        return datetime.fromisoformat(str(record.get('started_at', ''))).timestamp()
    except (TypeError, ValueError):
        return 0


def execution_summary(config_name, alive):
    """返回实例当日本地日期的执行汇总和最近 20 条记录。

    运行中的记录不计入已结束次数。进程已停止但记录仍为 running 时，仅在响应中
    标记为 interrupted，不补造结束时间；进程崩溃、手动停止和后端重启均由此覆盖。
    """
    path = _history_path(config_name)
    today = _now().date()
    records = []
    counts = {status: 0 for status in (*FINISHED_STATUSES, 'running')}
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(f'{path}.lock'):
        stored = _read_records(path)
    for source in stored:
        try:
            started = datetime.fromisoformat(str(source.get('started_at', '')))
        except (TypeError, ValueError):
            continue
        if started.astimezone().date() != today:
            continue
        record = dict(source)
        status = record.get('status')
        if status == 'running' and not alive:
            record['status'] = 'interrupted'
            record['reason'] = record.get('reason') or 'process_stopped'
            status = 'interrupted'
        if status not in counts:
            continue
        counts[status] += 1
        records.append(record)
    records.sort(key=_timestamp, reverse=True)
    return {
        'date': today.isoformat(),
        'total': sum(counts[status] for status in FINISHED_STATUSES),
        'counts': counts,
        'records': records[:SUMMARY_RECORDS],
    }
